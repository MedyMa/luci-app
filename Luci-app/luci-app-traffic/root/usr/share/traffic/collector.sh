#!/bin/sh
# collector.sh - per-application traffic accounting for luci-app-traffic.
#
# How the numbers are produced
# ---------------------------
#   1. /proc/net/nf_conntrack is sampled every <interval> seconds.  Every flow
#      carries packets=/bytes= per direction (nf_conntrack_acct is on by
#      default in this target tree), so the difference between two samples is
#      the traffic of that flow in that interval.
#   2. Optional observations and service logs provide short-lived names.
#      Only client-scoped hints or exact outbound tuples can name a flow.
#   3. The two catalogues (apps.tsv, categories.tsv) are large - a couple of
#      thousand applications over ~80k keys.  Reading them on every poll would
#      cost more than the accounting itself, so they are read ONLY when a host
#      name is seen for the first time: the answer is cached in
#      $STATE_DIR/namemap.tsv and the per-poll path reads just that cache.
#      A catalogue that changed under us (package upgrade) invalidates the
#      cache and every known host name is resolved again in one batch.
#   4. A flow is then given a name, in this order:
#        a. the host name itself, exactly, in the application table (DOMAIN and
#           full:host rules) - this is what separates music.163.com from 163.com;
#        b. the longest matching suffix in the application table (DOMAIN-SUFFIX
#           rules and bare domains) - note this handles multi-label suffixes
#           like co.uk without needing a public-suffix list;
#        c. the longest matching suffix in the category table (categories.tsv),
#           so infrastructure reads as CDN / Ads / Cloud rather than as a
#           meaningless host name;
#        d. the registrable domain itself - a website is identified by its
#           domain, which is what the reader actually recognises;
#        e. no DNS answer or conflicting labels for one address, a protocol bucket
#           derived from protocol and port: SSL/TLS, QUIC, HTTP, DNS, STUN,
#           RTSP, Email, Other.  This is why an unnamed encrypted flow shows
#           up as "SSL/TLS" instead of disappearing into an "unknown" heap.
#      A local source (possibly a proxy tunnel) without a LAN peer is
#      accounted separately, so it never doubles the client traffic it carries.
#
# State lives in /tmp/traffic (RAM).  Once an hour the session totals are
# appended to <datadir>/hourly.tsv and reset, which is the persistent history.
#
# The one thing this does change outside its own state is a pair of nftables
# counting chains of its own (table inet traffic_acct), used for the per-host
# byte counters.  It touches no firewall, DNS or proxy configuration: the chains
# only count, and they are removed when the service stops.  Set
# traffic.settings.accounting to 0 to leave the firewall alone entirely, in
# which case the client totals come from conntrack as they did before.

set -u

STATE_DIR=${STATE_DIR:-/tmp/traffic}
SELF_DIR=${SELF_DIR:-/usr/share/traffic}
CT=${CT:-/proc/net/nf_conntrack}
CFG_MODE=auto
IDENTITY='{"sources":[],"cx0":0}'
# uci is not in the same place on every build.  It is /sbin/uci on OpenWrt and
# ImmortalWrt, and the hard-coded /usr/bin/uci this used to carry does not fail
# loudly when it is wrong: uci_get() simply returns nothing, so every setting
# silently falls back to its default.  That is how traffic.settings.wan_if could
# be set, committed and read back correctly by hand (uci get prints it), and the
# collector still ignored it and measured the default-route device instead.
UCI=${UCI:-}
[ -n "$UCI" ] || UCI=$(command -v uci 2>/dev/null)
[ -n "$UCI" ] || UCI=/sbin/uci
# The device counters, and the routing tables that name the device to read.  The
# paths are overridable for the same reason STATE_DIR is: the offline suite has
# to be able to drive them without a router.
PROC_NET_DEV=${TRAFFIC_PROC_NET_DEV:-/proc/net/dev}
PROC_NET_ROUTE=${TRAFFIC_PROC_NET_ROUTE:-/proc/net/route}
PROC_NET_ROUTE6=${TRAFFIC_PROC_NET_ROUTE6:-/proc/net/ipv6_route}

CFG_ENABLED=1
CFG_INTERVAL=10
CFG_DATADIR=/etc/traffic
CFG_QUERYLOG=
CFG_LAN4=
CFG_VETO4=
ARP4_HOSTS=
CFG_LAN6=
CFG_VETO6=
NEIGH6_SNAPSHOT=
# the router's own addresses, space separated; a source matching one of
# these is the router, not a client
CFG_SELF=
# per-host byte counters in nftables, on top of the conntrack accounting: they
# do not depend on nf_conntrack_acct or on the connection table having room, and
# they are what makes the client totals authoritative
CFG_ACCT=1
# dnsmasq own query log, a second name source.  On a router where passwall has
# taken dnsmasq over, the client talks to dnsmasq and only part of the traffic
# reaches AdGuard Home, so this is often the only place both the device address
# and the proxied domains appear.  Empty means: use it if it exists.
CFG_DNSLOG=
# set once per round by account_clients(): 1 when the nft counters are running
# and own the client totals, 0 when the conntrack totals stand in for them
ACCT_ON=0
# and 1 there when the firewall has flow offloading on, which is what the summary
# reports so the page can say the nft counters are not seeing the forwarded
# traffic.  Declared here because the summary is built even on a round where
# account_clients() returned before reaching the assignment.
ACCT_OFFLOAD=0
# The device whose counters are the authoritative total.  Resolved once, by
# wan_if(); empty means no device could be identified, and then the attributed
# numbers are all there is to publish.
WAN_IF=
ALERT_SAMPLE=
CT_NEW_CPS=
CFG_APPMAP=$CFG_DATADIR/apps.tsv
CFG_CATEGORIES=$CFG_DATADIR/categories.tsv
CFG_RETENTION=7
CFG_TOP_APPS=300
CFG_TOP_CLIENTS=20
CFG_ICONS_FETCH=0
CFG_ICONS_URL=https://cdn.simpleicons.org
# Batch names without a matching connection. Active names and large
# batches are resolved immediately, including when the page is closed.
CFG_RESOLVE=30
# Upper bound on the (client, host, ip) map; older entries are dropped once an
# hour.  Names already resolved are kept separately, so this only bounds memory.
CFG_DNSMAP_MAX=50000
# Two-tier throughput history: a sharp recent window and a coarse long one.
# 10 s / 1 h keeps the shape of a burst, 1 min / 24 h gives the day's context;
# the point counts follow from these and the sampling interval.
CFG_SERIES_HOT=3600
CFG_SERIES_COLD=86400
SERIES10_MAX=360
SERIES60_MAX=1440
# one point per hour, a week of them: the third tier the week view reads
SERIES1H_MAX=168
# Startup size guard for history. The calendar reset also rolls live totals.
CFG_PURGE_MB=100

# Bumped whenever a change alters what the live counters mean.  They are running
# totals, so a change of meaning cannot be applied retroactively: after the fix
# that stopped the box's own LAN address from being a client, an upgraded router
# would otherwise keep showing "192.168.2.1" with tens of megabytes against it
# forever, because that row is already in clients.tsv and is only ever added to.
# On a mismatch the live counters are dropped and rebuilt; the history in
# <datadir> (series60, hourly) is left alone.
# 2: the series, the peak and the published total come from the WAN interface
# counters rather than from the attribution, which under flow offloading is a
# small fraction of the traffic.  The state that carries the old meaning is
# dropped on upgrade - including the device baseline, because a delta measured
# against a reading taken before the upgrade is not a delta of this session.
# 3: the hourly archive carries the hour's interface total as well.  Its snapshot
# (arch/wan.snap) does not exist on a router upgrading from 2, while wan.tsv
# already holds the whole session - so the first roll would have archived the
# session as one hour and the 1-hour view would have shown it as that hour's
# traffic.  Dropping the live counters restarts the device baseline, the same
# tradeoff as 2; the history in <datadir> is untouched, and the hours written
# before the upgrade simply carry no interface row, which the page reads as an
# attributed figure rather than as a total.
STATE_VERSION=3

log() { logger -t traffic "$*"; }

# ---------------------------------------------------------------- configuration
# Environment wins over uci, so the collector can be exercised offline (tests)
# and overridden in the field without touching the config file.
uci_get() {
    local key="$1" v=

    case "$key" in
        enabled)        v=${TRAFFIC_ENABLED:-} ;;
        interval)       v=${TRAFFIC_INTERVAL:-} ;;
        datadir)        v=${TRAFFIC_DATADIR:-} ;;
        identification) v=${TRAFFIC_IDENTIFICATION:-} ;;
        querylog)       v=${TRAFFIC_QUERYLOG:-} ;;
        lan4)           v=${TRAFFIC_LAN4:-} ;;
        lan6)           v=${TRAFFIC_LAN6:-} ;;
        self)           v=${TRAFFIC_SELF:-} ;;
        wan_if)         v=${TRAFFIC_WAN_IF:-} ;;
        accounting)     v=${TRAFFIC_ACCOUNTING:-} ;;
        dnsmasq_log)    v=${TRAFFIC_DNSLOG:-} ;;
        appmap)         v=${TRAFFIC_APPMAP:-} ;;
        categories)     v=${TRAFFIC_CATEGORIES:-} ;;
        retention_days) v=${TRAFFIC_RETENTION_DAYS:-} ;;
        top_apps)       v=${TRAFFIC_TOP_APPS:-} ;;
        top_clients)    v=${TRAFFIC_TOP_CLIENTS:-} ;;
        resolve_interval) v=${TRAFFIC_RESOLVE:-} ;;
        dnsmap_max)     v=${TRAFFIC_DNSMAP_MAX:-} ;;
        purge_size_mb)  v=${TRAFFIC_PURGE_MB:-} ;;
        icons_fetch)    v=${TRAFFIC_ICONS_FETCH:-} ;;
        icons_url)      v=${TRAFFIC_ICONS_URL:-} ;;
    esac
    if [ -n "$v" ]; then printf '%s\n' "$v"; return 0; fi

    [ -x "$UCI" ] && "$UCI" -q get "traffic.settings.$key" 2>/dev/null
}

# Take one fresh snapshot for the five settings that may change mid-run.
# Accept only plain scalar UCI output. Never evaluate configuration as shell.
# A different format, quoted apostrophe or multiline option uses uci_get.
round_options() {
    local data line key value header=
    ROUND_OPTIONS=
    ROUND_MODE=; ROUND_QUERYLOG=; ROUND_DNSLOG=; ROUND_ACCT=; ROUND_WAN=
    data=$("$UCI" -q show traffic.settings 2>/dev/null) || return 0
    [ "${#data}" -le 4096 ] || return 0
    while IFS= read -r line; do
        case "$line" in
            traffic.settings=traffic) header=1; continue ;;
            traffic.settings.*=\'*\') ;;
            *) return 0 ;;
        esac
        key=${line%%=*}
        value=${line#*=}; value=${value#\'}; value=${value%\'}
        case "$value" in *\'*|*\\*) return 0 ;; esac
        case "$key" in
            traffic.settings.identification) ROUND_MODE=$value ;;
            traffic.settings.querylog) ROUND_QUERYLOG=$value ;;
            traffic.settings.dnsmasq_log) ROUND_DNSLOG=$value ;;
            traffic.settings.accounting) ROUND_ACCT=$value ;;
            traffic.settings.wan_if) ROUND_WAN=$value ;;
        esac
    done <<EOF
$data
EOF
    ROUND_OPTIONS=$header
}

# Pending UCI edits and detached bridges are not accounting domains.
vlan_scope() {
    local run=/var/run/vlan-bridge root=/sys/class/net b vid idx pw six filter extra
    local key id alias f port gw prefix raw n pb pv pi pm pg rest cached stamp hosts
    VLAN_DEV= VLAN4= VLAN6= VLAN_GW= VLAN_KEY=
    [ -s "$run" ] && [ ! -e "$run.changing" ] && [ ! -e "$run.stopped" ] || return 0
    read -r b vid idx pw six filter extra <"$run" || return 0
    case "$b" in ''|*[!a-zA-Z0-9_-]*|"$1"|br-wan) return 0 ;; esac
    case "$vid:$idx" in *[!0-9:]*|:*|*:) return 0 ;; esac
    [ "$vid" -ge 2 ] && [ "$vid" -le 4094 ] && [ "$filter" = 1 ] && [ -z "$extra" ] || return 0
    key="$b $vid $idx"
    [ -d "$root/$b/brif/br-wan.$vid" ] &&
    read -r id <"$root/$b/ifindex" && [ "$id" = "$idx" ] &&
    read -r alias <"$root/$b/ifalias" && [ "$alias" = "vlan-bridge:$vid" ] &&
    read -r f <"$root/$b/bridge/vlan_filtering" && [ "$f" = 0 ] || return 0
    for port in ra0 rai0 rax0; do [ ! -d "$root/$b/brif/$port" ] || break; done
    [ -d "$root/$b/brif/$port" ] || return 0
    [ -s "$run.policy" ] && read -r n pb pv pi pm pg rest <"$run.policy" &&
        [ "$pb $pv $pi" = "$key" ] || return 0
    if [ -s "$run.scope" ]; then
        read -r pb pv pi gw prefix raw extra <"$run.scope" &&
        [ "$pb $pv $pi $raw" = "$key $pw" ] && [ -z "$extra" ] || return 0
    elif [ "$pw" = 1 ]; then
        gw=$pg
        prefix=${rest##* }
    else
        return 0
    fi
    case "$six:$prefix" in
        0:-|1:*:*/64) ;;
        *) return 0 ;;
    esac
    case "$pw:$pm" in
        0:bridge) [ "$prefix" = - ] || return 0 ;;
        1:*:*) [ "$gw" = "$pg" ] && [ "$prefix" = "${rest##* }" ] || return 0 ;;
        *) return 0 ;;
    esac
    case "$gw" in ''|*[!0-9.]*) return 0 ;; esac
    case "$prefix" in *[!a-fA-F0-9:/-]*) return 0 ;; esac
    VLAN_KEY="$b:$vid:$idx:$gw:$pw:$prefix"
    VLAN_DEV=$b
    VLAN_GW=$gw
    [ -n "$LAN4_OVERRIDE" ] || VLAN4="${gw%.*}.0/24"
    if [ -z "$LAN6_OVERRIDE" ]; then
        if [ "$six" = 1 ] && [ "$prefix" != - ]; then
            VLAN6=$prefix
        elif [ -s "$STATE_DIR/vlan6.hosts" ] && read -r cached stamp hosts <"$STATE_DIR/vlan6.hosts" &&
             [ "$cached" = "$b:$vid:$idx:$gw" ] && read -r raw rest </proc/uptime; then
            # An unnumbered bridge cannot prove a whole IPv6 prefix.
            case "$stamp" in ''|*[!0-9]*) return 0 ;; esac
            raw=${raw%%.*}
            if [ "$raw" -ge "$stamp" ] && [ "$((raw - stamp))" -le 30 ]; then VLAN6=$hosts; fi
        fi
    fi
}

# Refresh both the network and its owners. Using the first address as a
# permanent /24 misses secondary subnets and charges siblings on smaller LANs.
refresh_lan4() {
    local br="$1" snapshot parsed error=
    snapshot=$(ip -4 addr show dev "$br" 2>/dev/null) || { snapshot=; error=all; }
    parsed=$(printf '%s\n' "$snapshot" | awk "$LAN6_AWK"'
        function flush4() {
            if (!valid) return
            own=own addr " "
            if (usable) add4(spec)
            valid=0
        }
        $1=="inet" {
            flush4()
            spec=$2
            split(spec,parts,"/")
            addr=parts[1]
            valid=(number4(addr)>=0 && !/tentative|dadfailed/)
            usable=(spec ~ /\/[0-9]+$/ && /scope global/)
        }
        /valid_lft[ \t]+0(sec)?([ \t]|$)/ { valid=0 }
        END { flush4(); print v4list "|" own }
    ') || parsed="|"
    CFG_LAN4=${LAN4_OVERRIDE:-${parsed%%|*}}
    [ -z "$VLAN4" ] || CFG_LAN4="${CFG_LAN4:+$CFG_LAN4 }$VLAN4"
    SELF4=${parsed#*|}
    # One ARP read for both the veto list and optional nft candidates.
    # A missing neighbour on a routed LAN is not proof of a conflict.
    ARP4_HOSTS=
    CFG_VETO4=$error
    [ -n "$CFG_LAN4" ] || return 0
    CFG_VETO4=all
    parsed=$(awk -v dev="$br" -v tagged="$VLAN_DEV" -v gateway="$VLAN_GW" -v lan4="$CFG_LAN4" -v own=" ${SELF_OVERRIDE:-$SELF4} " "$LAN6_AWK"'
        $3 ~ /^0x[0-9a-fA-F]*[2367abABefEF]$/ && $6!="" {
            ip=$1; hw=tolower($4)
            if (number4(ip)<0 || !lan(ip) || index(own," " ip " ") ||
                length(hw)!=17 || hw!~/^[0-9a-f][02468ace]:/ || hw=="00:00:00:00:00:00" ||
                split(hw,oct,":")!=6) next
            for (j=1;j<=6;j++) if (oct[j]!~/^[0-9a-f][0-9a-f]$/) next
            if (($6!=dev && !($6==tagged && int(number4(ip)/256)==int(number4(gateway)/256))) ||
                ((ip in seen) && seen[ip]!=hw)) bad[ip]=1
            seen[ip]=hw
        }
        END {
            for (ip in seen) {
                if (ip in bad) {
                    if (++count>256) { print "all|"; exit }
                    vetoes=vetoes ip " "
                } else hosts=hosts ip " "
            }
            print vetoes "|" hosts
        }' "$CFG_ARPFILE" 2>/dev/null) || return 0
    CFG_VETO4=${parsed%%|*}
    ARP4_HOSTS=${parsed#*|}
}

# One snapshot per scan. A failed command may have emitted partial output.
refresh_lan6() {
    local br snapshot parsed local_addrs
    br=$(detect_lan_dev)
    ROUND_LAN_DEV=$br
    vlan_scope "$br"
    refresh_lan4 "$br"
    snapshot=$(ip -6 addr show dev "$br" 2>/dev/null) || snapshot=
    parsed=$(printf '%s\n' "$snapshot" | awk -v lan6="$LAN6_OVERRIDE" "$LAN6_AWK"'
        function flush6() {
            if (valid) own=own addr " "
            if (usable && valid && lan6=="") add6(spec)
            valid=0
            usable=0
        }
        $1=="inet6" {
            flush6()
            spec=$2
            split(spec,parts,"/")
            addr=full6(parts[1])
            if (!length(addr)) next
            valid=!/tentative|dadfailed/
            usable=(addr ~ /^([23]|f[cd])/ && spec ~ /\/[0-9]+$/ && /scope global/)
        }
        /valid_lft[ \t]+0(sec)?([ \t]|$)/ { valid=0 }
        END { flush6(); print v6list "|" own }
    ')
    CFG_LAN6=${parsed%%|*}
    [ -z "$VLAN6" ] || CFG_LAN6="${CFG_LAN6:+$CFG_LAN6 }$VLAN6"
    CFG_SELF=$SELF_OVERRIDE
    if [ -z "$CFG_SELF" ]; then
        # Include local WAN sources. Never infer ownership from a prefix miss.
        local_addrs=$(ip addr show scope global 2>/dev/null) || local_addrs=
        CFG_SELF=$(printf '%s\n' "$local_addrs" | awk -v br="$br" -v base="$SELF4${parsed#*|}" "$LAN6_AWK"'
            function emit() { if (addr!="") printf "%s ",addr; addr="" }
            BEGIN { printf "%s",base }
            /^[0-9]+:/ { emit(); dev=$2; sub(/[:@].*/, "", dev) }
            $1=="inet" || $1=="inet6" {
                emit()
                if (dev=="" || dev==br || /tentative|dadfailed/) next
                split($2,f,"/"); addr=($1=="inet6" ? full6(f[1]) : f[1])
            }
            /valid_lft[ \t]+0(sec)?([ \t]|$)/ { addr="" }
            END { emit() }')
    fi
    # Exclude the upstream gateway and reserved addresses from subscribers.
    [ -z "$VLAN_GW" ] || CFG_SELF="$CFG_SELF $VLAN_GW ${VLAN_GW%.*}.0 ${VLAN_GW%.*}.255"
    # Conflicting live neighbours veto a prefix match. Absence alone
    # cannot rule out a routed client. Bound the list passed to exec.
    # Only a successful dump can clear a conflict. Discard even nonempty
    # output on failure and suppress IPv6 attribution until a good scan.
    if ! NEIGH6_SNAPSHOT=$(ip -6 neigh show 2>/dev/null); then
        NEIGH6_SNAPSHOT=
        CFG_VETO6=all
        return 0
    fi
    CFG_VETO6=$(printf '%s\n' "$NEIGH6_SNAPSHOT" | awk -v dev="$br" -v tagged="$VLAN_DEV" -v lan6="$CFG_LAN6" "$LAN6_AWK"'
        $2=="dev" && $4=="lladdr" && !/FAILED|INCOMPLETE/ {
            a=full6($1)
            if (!lan(a)) next
            if (($3!=dev && $3!=tagged) || ((a in seen) && seen[a]!=$5)) bad[a]=1
            seen[a]=$5
        }
        END {
            for (a in bad) {
                if (++count>256) { print "all"; exit }
                list=list a " "
            }
            print list
        }') || CFG_VETO6=all
}

# Store new DNS answers in the same form as conntrack. The classifier
# also accepts compact records left by earlier releases.
DNSKEY_AWK='
    # DNS logs may use compact or unpadded IPv6, unlike the kernel.
    function dnskey(a,   h,L,R,n,nl,nr,i,s,v) {
        if (length(a)==39 || a ~ /^[0-9.]+$/) return a
        if (a !~ /^[0-9a-f:]+$/) return ""
        n=split(a,h,"::")
        nl=h[1]==""?0:split(h[1],L,":")
        nr=n==1||h[2]==""?0:split(h[2],R,":")
        if (n>2 || (n==1 && nl!=8) || (n==2 && nl+nr>=8)) return ""
        for (i=1; i<=8; i++) {
            v=i<=nl?L[i]:(i>8-nr?R[i-8+nr]:"0")
            if (!length(v) || length(v)>4) return ""
            s=s (i>1?":":"") substr("0000" v,length(v)+1)
        }
        return s
    }
'

detect_querylog() {
    local wl
    wl=$($UCI -q get AdGuardHome.AdGuardHome.workdir 2>/dev/null)
    if [ -n "$wl" ] && [ -r "$wl/data/querylog.json" ]; then
        printf '%s/data/querylog.json\n' "$wl"
        return
    fi
    for wl in /etc/config/adGuardConfig/workspace /etc/AdGuardHome /var/lib/AdGuardHome; do
        [ -r "$wl/data/querylog.json" ] && { printf '%s/data/querylog.json\n' "$wl"; return; }
    done
    printf '/etc/config/adGuardConfig/workspace/data/querylog.json\n'
}

# The dnsmasq query log, if one has been configured.  It is only written when
# dnsmasq has both log-queries and a file log-facility, so the usual case is
# "not there" and that is not an error.
detect_dnslog() {
    local f
    f=$($UCI -q get 'dhcp.@dnsmasq[0].logfacility' 2>/dev/null)
    case "$f" in /*) [ -f "$f" ] && { printf '%s\n' "$f"; return; } ;; esac
    for f in /tmp/dnsmasq.log /var/log/dnsmasq.log /tmp/dnsmasq/dnsmasq.log; do
        [ -r "$f" ] && { printf '%s\n' "$f"; return; }
    done
}

load_config() {
    local v
    v=$(uci_get enabled);      [ -n "$v" ] && CFG_ENABLED=$v
    v=$(uci_get interval);     [ -n "$v" ] && CFG_INTERVAL=$v
    v=$(uci_get datadir);      [ -n "$v" ] && CFG_DATADIR=$v
    LAN4_OVERRIDE=$(uci_get lan4)
    LAN4_OVERRIDE=${LAN4_OVERRIDE:-$CFG_LAN4}
    LAN6_AWK=$(cat "$SELF_DIR/lan6.awk") || exit 1
    LAN6_OVERRIDE=$(uci_get lan6)
    SELF_OVERRIDE=$(uci_get self)
    refresh_lan6
    v=$(uci_get accounting);   [ -n "$v" ] && CFG_ACCT=$v
    v=$(uci_get appmap);       [ -n "$v" ] && CFG_APPMAP=$v
    [ -n "$CFG_APPMAP" ] || CFG_APPMAP=$CFG_DATADIR/apps.tsv
    # the category table sits next to the application table, so relocating one
    # relocates the other
    v=$(uci_get categories)
    if [ -n "$v" ]; then
        CFG_CATEGORIES=$v
    elif [ -f "${CFG_APPMAP%/*}/categories.tsv" ]; then
        CFG_CATEGORIES="${CFG_APPMAP%/*}/categories.tsv"
    fi
    v=$(uci_get retention_days); [ -n "$v" ] && CFG_RETENTION=$v
    v=$(uci_get top_apps);       [ -n "$v" ] && CFG_TOP_APPS=$v
    v=$(uci_get top_clients);    [ -n "$v" ] && CFG_TOP_CLIENTS=$v
    v=$(uci_get icons_fetch);    [ -n "$v" ] && CFG_ICONS_FETCH=$v
    v=$(uci_get icons_url);      [ -n "$v" ] && CFG_ICONS_URL=$v
    v=$(uci_get resolve_interval); [ -n "$v" ] && CFG_RESOLVE=$v
    v=$(uci_get dnsmap_max);     [ -n "$v" ] && CFG_DNSMAP_MAX=$v
    v=$(uci_get purge_size_mb);  [ -n "$v" ] && CFG_PURGE_MB=$v

    CFG_ALERT_PPS=$(uci_get alert_pps)
    CFG_ALERT_CPS=$(uci_get alert_cps)
    CFG_ALERT_DROPS=$(uci_get alert_drops)
    CFG_ALERT_SECONDS=$(uci_get alert_seconds)

    # sanity
    case "$CFG_INTERVAL" in ''|*[!0-9]*) CFG_INTERVAL=10 ;; esac
    [ "$CFG_INTERVAL" -lt 2 ] && CFG_INTERVAL=2
    case "$CFG_RETENTION" in ''|*[!0-9]*) CFG_RETENTION=7 ;; esac
    case "$CFG_TOP_APPS" in ''|*[!0-9]*) CFG_TOP_APPS=300 ;; esac
    case "$CFG_TOP_CLIENTS" in ''|*[!0-9]*) CFG_TOP_CLIENTS=20 ;; esac
    case "$CFG_ICONS_FETCH" in 1) ;; *) CFG_ICONS_FETCH=0 ;; esac
    case "$CFG_RESOLVE" in ''|*[!0-9]*) CFG_RESOLVE=30 ;; esac
    case "$CFG_DNSMAP_MAX" in ''|*[!0-9]*) CFG_DNSMAP_MAX=50000 ;; esac
    case "$CFG_PURGE_MB" in ''|*[!0-9]*) CFG_PURGE_MB=100 ;; esac
    # how many samples each tier keeps, from the configured interval
    case "${TRAFFIC_SERIES_HOT:-}" in ''|*[!0-9]*) ;; *) CFG_SERIES_HOT=$TRAFFIC_SERIES_HOT ;; esac
    case "${TRAFFIC_SERIES_COLD:-}" in ''|*[!0-9]*) ;; *) CFG_SERIES_COLD=$TRAFFIC_SERIES_COLD ;; esac
    SERIES10_MAX=$((CFG_SERIES_HOT / CFG_INTERVAL))
    [ "$SERIES10_MAX" -lt 2 ] && SERIES10_MAX=2
    SERIES60_MAX=$((CFG_SERIES_COLD / 60))
    [ "$SERIES60_MAX" -lt 2 ] && SERIES60_MAX=2
}

# ------------------------------------------------------------- maintenance
# A size-triggered cleanup is independent of the monthly accounting reset.
auto_purge() {
    local kb limit why=
    kb=$(du -sk "$CFG_DATADIR" 2>/dev/null | awk '{ print $1 }')
    case "$kb" in ''|*[!0-9]*) kb=0 ;; esac

    limit=$((CFG_PURGE_MB * 1024))
    if [ "$limit" -gt 0 ] && [ "$kb" -ge "$limit" ]; then
        why="size ${kb}KB"
    fi

    if [ -n "$why" ]; then
        # Invalidate the mobile/RPC snapshot while removing archived rows.
        history_write clear_stored_history || { log "history purge deferred"; return 1; }
        # The session survives a reload. Keep its subtraction baselines too,
        # or the entire session will appear as new bytes in the open hour.
        # Expiring DNS history must not break a still-live connection pin.
        log "purged traffic history ($why)"
    fi
    return 0
}

clear_stored_history() {
    printf '' > "$CFG_DATADIR/hourly.tsv" &&
        printf '' > "$CFG_DATADIR/series60.tsv" &&
        printf '' > "$CFG_DATADIR/series1h.tsv"
}

# Roll the billing period without resetting absolute counters, CT lifetimes,
# active name pins or the independent realtime worker. The durable month is
# advanced last so interruption before publication is safe to retry.
reset_month() {
    local file
    [ ! -d "$STATE_DIR/arch/pending" ] || finish_hour recover || return 1
    clear_stored_history || return 1
    for file in totals.tsv clients.tsv ac.tsv acct.tsv series10.tsv peaks.tsv \
                arch/totals.tsv arch/clients.tsv arch/ac.tsv; do
        printf '' > "$STATE_DIR/$file" || return 1
    done
    printf '0\n' > "$STATE_DIR/router.tsv" || return 1
    printf '0\t0\t0\t0\n' > "$STATE_DIR/stat.tsv" || return 1
    printf '0\n0\n' > "$STATE_DIR/wan.tsv" || return 1
    printf '0\n0\n0\n' > "$STATE_DIR/minute.tsv" || return 1
    rm -f "$STATE_DIR/arch/router" "$STATE_DIR/arch/wan.snap" "$STATE_DIR/peaks.base" \
        "$STATE_DIR/cur.apps" "$STATE_DIR/cur.clients" "$STATE_DIR/cur.router" \
        "$STATE_DIR/cur.iface" "$STATE_DIR/cur.hour" "$STATE_DIR/summary.json" \
        "$STATE_DIR/window.json" "$STATE_DIR/sample.tsv" "$STATE_DIR/wan.delta" || return 1
    printf '%s\n' "$SAMPLE_HOUR" > "$STATE_DIR/hour" || return 1
    mv -f "$CFG_DATADIR/.traffic-month.new" "$CFG_DATADIR/.traffic-month" || return 1
    PEAK_FILE=
    SAMPLE_N=0
    MONTH_RESET=1
}

check_month() {
    local month="${SAMPLE_HOUR%??????}" marker="$CFG_DATADIR/.traffic-month" prior=
    MONTH_RESET=0
    case "$month" in 20[2-9][0-9]-0[1-9]|20[2-9][0-9]-1[012]) ;; *) return 0 ;; esac
    [ "$month" != "${ACCOUNT_MONTH:-}" ] || return 0
    if [ -s "$marker" ]; then
        IFS= read -r prior < "$marker" || prior=
    fi
    if [ -z "$prior" ] && [ -s "$STATE_DIR/purge.month" ]; then
        IFS= read -r prior < "$STATE_DIR/purge.month" || prior=
    fi
    case "$prior" in
        20[2-9][0-9]-0[1-9]|20[2-9][0-9]-1[012])
            # Backward clock adjustments must never replay a reset.
            if [ "${month%-*}${month#*-}" -lt "${prior%-*}${prior#*-}" ]; then return 0; fi ;;
        *) prior= ;;
    esac
    if [ "$prior" != "$month" ] || [ ! -f "$marker" ]; then
        if [ -n "$prior" ] && [ "$month" != "$prior" ]; then
            printf '%s\n' "$month" > "$marker.new" || return 1
            history_write reset_month || return 1
            log "monthly totals reset for $month"
        else
            # Keep accounting available on first start with read-only storage.
            { printf '%s\n' "$month" > "$marker.new" && mv -f "$marker.new" "$marker"; } ||
                log "using volatile month marker"
        fi
    fi
    ACCOUNT_MONTH=$month
    printf '%s\n' "$month" > "$STATE_DIR/purge.month"
}

# ---------------------------------------------------------------- state
init_state() {
    local v
    mkdir -p "$STATE_DIR" "$CFG_DATADIR" "$STATE_DIR/arch" || exit 1
    v=$(sed -n '1p' "$STATE_DIR/version" 2>/dev/null)
    if [ "$v" != "$STATE_VERSION" ]; then
        # The live counters are running totals, so a change in what they mean
        # cannot be applied to the existing numbers - they have to be rebuilt.
        # flow.state is kept on purpose: it is the conntrack baseline the next
        # delta is measured against, and clearing it would count every open
        # flow from zero once.
        rm -f "$STATE_DIR/totals.tsv" "$STATE_DIR/clients.tsv" "$STATE_DIR/router.tsv" \
              "$STATE_DIR/stat.tsv" "$STATE_DIR/ac.tsv" \
              "$STATE_DIR/acct.undo" "$STATE_DIR/acct.tsv" "$STATE_DIR/acct.abs" "$STATE_DIR/acct.hosts" "$STATE_DIR/acct.rebase" "$STATE_DIR/acct.ct-overlap" \
              "$STATE_DIR/wan.abs" "$STATE_DIR/wan.tsv" "$STATE_DIR/wan.delta"
        # the counters these snapshots were taken from are gone, so they would
        # only produce a clamped-to-zero delta for the hour they are lost in
        rm -rf "$STATE_DIR/arch"
        mkdir -p "$STATE_DIR/arch"
        printf '%s\n' "$STATE_VERSION" > "$STATE_DIR/version"
        [ -n "$v" ] && log "state schema $v -> $STATE_VERSION: live counters reset"
    fi
    if [ -d "$STATE_DIR/arch/pending" ]; then
        finish_hour recover || log "history recovery deferred, live accounting remains active"
    fi
    recover_client_commit || exit 1
    if [ ! -f "$STATE_DIR/identity.json" ]; then
        rm -f "$STATE_DIR/pins.tsv" "$STATE_DIR/observer.json" "$STATE_DIR/observed.json"
        : > "$STATE_DIR/dnsmap.tsv"
    fi
    [ -f "$STATE_DIR/flow.state" ] || : > "$STATE_DIR/flow.state"
    [ -f "$STATE_DIR/dnsmap.tsv" ] || : > "$STATE_DIR/dnsmap.tsv"
    [ -f "$STATE_DIR/totals.tsv" ] || : > "$STATE_DIR/totals.tsv"
    [ -f "$STATE_DIR/clients.tsv" ] || : > "$STATE_DIR/clients.tsv"
    [ -s "$STATE_DIR/router.tsv" ] || printf '0\n' > "$STATE_DIR/router.tsv"
    [ -s "$STATE_DIR/stat.tsv" ] || printf '0\t0\t0\t0\n' > "$STATE_DIR/stat.tsv"
    [ -f "$STATE_DIR/ac.tsv" ] || : > "$STATE_DIR/ac.tsv"
    [ -f "$STATE_DIR/namemap.tsv" ] || : > "$STATE_DIR/namemap.tsv"
    [ -f "$STATE_DIR/series10.tsv" ] || : > "$STATE_DIR/series10.tsv"
    [ -f "$STATE_DIR/minute.tsv" ] || printf '0\n0\n0\n' > "$STATE_DIR/minute.tsv"
    [ -f "$CFG_DATADIR/series60.tsv" ] || : > "$CFG_DATADIR/series60.tsv"
    [ -f "$CFG_DATADIR/series1h.tsv" ] || : > "$CFG_DATADIR/series1h.tsv"
    [ -f "$STATE_DIR/nmtime" ] || printf '0\n' > "$STATE_DIR/nmtime"
    # completed rounds: a snapshot written at startup means collected_at alone no
    # longer says whether a full round has run, and this is what both the page
    # and the offline suite use to tell "started" from "working"
    [ -f "$STATE_DIR/rounds" ] || printf '0\n' > "$STATE_DIR/rounds"
    [ -f "$STATE_DIR/pending" ] || printf '0\n' > "$STATE_DIR/pending"
    # Baseline per-client app totals once when upgrading from a session-only aggregate.
    if [ -s "$STATE_DIR/arch/totals.tsv" ] && [ ! -e "$STATE_DIR/arch/ac.tsv" ]; then
        cp "$STATE_DIR/ac.tsv" "$STATE_DIR/arch/ac.tsv"
    fi
    [ -f "$CFG_DATADIR/hourly.tsv" ] || : > "$CFG_DATADIR/hourly.tsv"
}

# Re-evaluate sources without restarting nft, WAN or conntrack baselines.
identification_mode() {
    local mode="${TRAFFIC_IDENTIFICATION:-${ROUND_MODE:-}}"
    [ -n "${ROUND_OPTIONS:-}" ] || mode=$(uci_get identification)
    case "$mode" in
        auto|'') CFG_MODE=auto ;;
        adguard) CFG_MODE=adguard ;;
        *) CFG_MODE=independent ;;
    esac
}

worker_stop() {
    if [ -n "${WORKER_PID:-}" ]; then
        printf 'stop\n' >&7 || :
        if [ "${1:-}" = timeout ]; then kill "$WORKER_PID" 2>/dev/null || :; fi
        wait "$WORKER_PID" 2>/dev/null || :
        WORKER_PID=
        exec 7>&- 8>&-
    fi
    if [ -n "${WORKER_DIR:-}" ]; then
        rm -f "$WORKER_DIR/in" "$WORKER_DIR/out" "$WORKER_DIR/request"
        rmdir "$WORKER_DIR" 2>/dev/null || :
        WORKER_DIR=
    fi
}

worker_ready() {
    local ready
    [ "${TRAFFIC_RESIDENT:-1}" = 1 ] && [ -r "$SELF_DIR/worker.py" ] || return 1
    if [ -n "${WORKER_PID:-}" ]; then
        kill -0 "$WORKER_PID" 2>/dev/null && return 0
        worker_stop
    fi
    WORKER_DIR=$(python3 -BS "$SELF_DIR/worker.py" --prepare "$STATE_DIR") &&
        [ -p "$WORKER_DIR/in" ] && [ -p "$WORKER_DIR/out" ] || {
            TRAFFIC_RESIDENT=0
            return 1
        }
    exec 7<>"$WORKER_DIR/in" 8<>"$WORKER_DIR/out"
    python3 -BS "$SELF_DIR/worker.py" "$STATE_DIR" "$WORKER_DIR" "$$" <&7 >&8 7>&- 8>&- &
    WORKER_PID=$!
    if IFS= read -r -t 3 ready <&8 && [ "$ready" = ready ]; then
        if [ -z "${WORKER_LOGGED:-}" ]; then
            log "resident identity and window worker ready"
            WORKER_LOGGED=1
        fi
        return 0
    fi
    worker_stop timeout
    TRAFFIC_RESIDENT=0
    return 1
}

worker_call() {
    local operation="$1" response= failures
    shift
    WORKER_RESULT=
    # Only a short notification travels over the pipe. The NUL-delimited
    # payload can include empty paths, whitespace and a multi-line NDP dump.
    if printf '%s\000' "$@" > "$WORKER_DIR/request" &&
       printf '%s\n' "$operation" >&7 && IFS= read -r -t 4 response <&8; then
        case "$response" in
            'ok '*|'last '*)
                WORKER_RESULT=${response#* }
                case "$operation" in
                    identity) IDENTITY_FAILURES=0 ;;
                    window) WINDOW_FAILURES=0 ;;
                esac
                case "$response" in 'last '*) worker_stop ;; esac
                return 0 ;;
        esac
    fi
    # Never replay a possibly completed CX0 submission or PPE window.
    if [ "$response" = failed ]; then worker_stop; else worker_stop timeout; fi
    # Successful identity calls must not hide repeated window failures.
    case "$operation" in
        identity) failures=$((${IDENTITY_FAILURES:-0} + 1)); IDENTITY_FAILURES=$failures ;;
        window) failures=$((${WINDOW_FAILURES:-0} + 1)); WINDOW_FAILURES=$failures ;;
    esac
    if [ "$failures" -ge 2 ]; then
        TRAFFIC_RESIDENT=0
        log "resident $operation failed twice, using one-shot helpers"
    fi
    return 1
}

publish_window() {
    if worker_ready; then
        worker_call window "$CFG_MODE" "$CFG_INTERVAL"
    else
        timeout 2 python3 -BS "$SELF_DIR/window.py" "$STATE_DIR" "$CFG_MODE" "$CFG_INTERVAL"
    fi
}

identify() {
    local dev result neighbours= project=0 resident=
    ROUND_NAMES=
    ROUND_HINTS=
    ROUND_LABELS=
    WINDOW_DONE=0
    identification_mode
    CFG_QUERYLOG=
    CFG_DNSLOG=
    if [ "$CFG_MODE" != independent ]; then
        CFG_QUERYLOG=${TRAFFIC_QUERYLOG:-${ROUND_QUERYLOG:-}}
        [ -n "${ROUND_OPTIONS:-}" ] || CFG_QUERYLOG=$(uci_get querylog)
        # Older defaults saved a guessed path at install time.
        if [ -z "$CFG_QUERYLOG" ] || { [ "$CFG_QUERYLOG" = /etc/config/adGuardConfig/workspace/data/querylog.json ] && [ ! -f "$CFG_QUERYLOG" ]; }; then
            CFG_QUERYLOG=$(detect_querylog)
        fi
    fi
    if [ "$CFG_MODE" = auto ]; then
        CFG_DNSLOG=${TRAFFIC_DNSLOG:-${ROUND_DNSLOG:-}}
        [ -n "${ROUND_OPTIONS:-}" ] || CFG_DNSLOG=$(uci_get dnsmasq_log)
        [ -n "$CFG_DNSLOG" ] || CFG_DNSLOG=$(detect_dnslog)
    fi
    dev=${ROUND_LAN_DEV:-$(detect_lan_dev)}
    [ -z "$VLAN_KEY" ] || dev="$dev,$VLAN_KEY"
    # Reuse the dump that produced the veto list. Keep large dumps out
    # of execve and let the helper request a device-only view instead.
    if [ -n "${ROUND_LAN_DEV:-}" ] && [ "$CFG_VETO6" != all ] && [ "${#NEIGH6_SNAPSHOT}" -le 32768 ]; then
        neighbours="dump:$NEIGH6_SNAPSHOT"
    fi
    [ ! -s "$STATE_DIR/flow.delta" ] || project=1
    if worker_ready; then
        resident=1
        result=
        worker_call identity "$CFG_MODE" "$dev" "$CFG_QUERYLOG" "$CFG_DNSLOG" "$CFG_DNSMAP_MAX" \
            "$neighbours" "$project" "${NAME_LIMIT:-50000}" "$CFG_VETO4" "$CFG_VETO6" "$CFG_SELF" &&
            result=$WORKER_RESULT
    else
        result=$(TRAFFIC_SCAN_NAMES=1 TRAFFIC_ACTIVE_HINTS="$project" TRAFFIC_NAME_LIMIT="${NAME_LIMIT:-50000}" \
        TRAFFIC_NEIGH6="$neighbours" TRAFFIC_VETO4="$CFG_VETO4" TRAFFIC_VETO6="$CFG_VETO6" TRAFFIC_LOCAL="$CFG_SELF" \
        timeout 3 python3 -BS "$SELF_DIR/identity.py" "$STATE_DIR" "$CFG_MODE" "$dev" \
        "$CFG_QUERYLOG" "$CFG_DNSLOG" "$CFG_DNSMAP_MAX" "$@") || result=
    fi
    if [ -n "$result" ]; then
        case "$result" in
            window:*) WINDOW_DONE=1; result=${result#window:} ;;
            failed:*) WINDOW_DONE=failed; result=${result#failed:} ;;
        esac
        # Only trust files acknowledged by this invocation. An empty
        # projection is valid, including after all matching hints expired.
        case "$result" in
            active:*) ROUND_HINTS="$STATE_DIR/active-dns.tsv"; result=${result#active:} ;;
        esac
        case "$result" in
            labels:*) ROUND_LABELS="$STATE_DIR/active-names.tsv"; result=${result#labels:} ;;
        esac
        case "$result" in
            names:*'|'*) ROUND_NAMES=${result%%|*}; ROUND_NAMES=${ROUND_NAMES#names:}; result=${result#*|} ;;
        esac
        [ -r "$ROUND_HINTS" ] || ROUND_HINTS=
        [ -r "$ROUND_LABELS" ] || ROUND_LABELS=
        IDENTITY=$result
    else
        WINDOW_DONE=failed
        IDENTITY='{"sources":[],"cx0":0,"unavailable":true}'
        : > "$STATE_DIR/dnsmap.tsv"
        : > "$STATE_DIR/devices.tsv"
        rm -f "$STATE_DIR/window-devices.tsv" "$STATE_DIR/affiliations.tsv"
        : > "$STATE_DIR/cx0.tsv"
        # Suppress all unacknowledged evidence this round. Preserve the DNS
        # cursor and lifetime pins through a worker restart. Only a successful
        # enrichment can republish the matching scope and owner epoch.
        rm -f "$STATE_DIR/observer.json" "$STATE_DIR/epoch"
        if [ -z "$resident" ]; then
            rm -f "$STATE_DIR/pins.tsv" "$STATE_DIR/identity.json"
        fi
    fi
}

# ---------------------------------------------------------------- name resolution
# The catalogues are large (apps.tsv is ~80k keys), so they are read only when
# a host name is seen for the first time.  namemap.tsv then holds the answer:
#
#   <host name> <TAB> app|cat|site <TAB> <display name>
#
# classify() reads only that file, which is why the poll stays cheap no matter
# how big the catalogue grows.

# Fingerprint used to notice that the catalogue was replaced under us.
catalog_fingerprint() {
    if command -v stat >/dev/null 2>&1 && [ -r "$CFG_APPMAP" ] && [ -r "$CFG_CATEGORIES" ]; then
        stat -L -c '%d:%i:%y:%z:%s' "$CFG_APPMAP" "$CFG_CATEGORIES" 2>/dev/null && return
    fi
    printf '%s:%s\n' \
        "$(wc -c 2>/dev/null < "$CFG_APPMAP" || echo 0)" \
        "$(wc -c 2>/dev/null < "$CFG_CATEGORIES" || echo 0)"
}

# Do not leave the only delta of a short connection under a temporary
# website label. Unused names still wait for the normal batch or resolveNow.
active_name() {
    [ -s "$STATE_DIR/flow.delta" ] || return 1
    awk -F'\t' -v new="$STATE_DIR/newhosts.txt" -v hints="${ROUND_HINTS:-$STATE_DIR/dnsmap.tsv}" '
        BEGIN {
            while ((getline host < new)>0) fresh[host]=1
            close(new)
            while ((getline l < hints)>0) {
                split(l,f,"\t")
                if (f[2] in fresh) targets[f[1],f[3]]=1
            }
            close(hints)
        }
        {
            split($1,f,"[|]")
            if (f[7]=="z:0" && (f[3] SUBSEP f[5]) in targets) { found=1; exit }
        }
        END { exit !found }' "$STATE_DIR/flow.delta"
}

# Resolve a batch of host names against the catalogue.  Prints namemap rows.
SITE_AWK='
    function app_of(d,   n, p, last2) {
        if (d == "") return ""
        n = split(d, p, ".")
        if (n < 2) return d
        last2 = p[n-1] "." p[n]
        if (n >= 4 && p[n-2] "." last2 == "blogspot.co.uk") return p[n-3] "." p[n-2] "." last2
        if (n >= 3 && index(" com.cn net.cn org.cn gov.cn edu.cn co.uk org.uk ac.uk gov.uk net.uk com.au net.au org.au edu.au gov.au co.jp ne.jp or.jp ac.jp go.jp co.nz net.nz org.nz co.kr com.tw com.hk com.sg com.br co.in co.za github.io gitlab.io codeberg.page pages.dev workers.dev vercel.app netlify.app appspot.com firebaseapp.com web.app blogspot.com wordpress.com notion.site cloudfront.net azurewebsites.net azurestaticapps.net herokuapp.com readthedocs.io readthedocs.org surge.sh duckdns.org ddns.net synology.me myqnapcloud.com r2.dev ", " " last2 " "))
            return p[n-2] "." last2
        return last2
    }
'

# Bucket each rule key, including single-label suffixes. The reader
# still compares full keys, so collisions only cost an extra comparison.
BUCKET_AWK='
    function bucket(s,    i,b) {
        b=length(s)
        for (i=1;i<=8 && i<=length(s);i++)
            b=(b*33+index("abcdefghijklmnopqrstuvwxyz0123456789-.",substr(s,i,1)))%64
        return b
    }
'

# The collector lock serializes index writers. Publish the marker last and
# require a trailer on each shard to detect truncation or partial cleanup.
build_catalog_index() {
    local dir="$1"
    [ -r "$CFG_APPMAP" ] && [ -r "$CFG_CATEGORIES" ] || return 1
    mkdir -p "$dir" && [ ! -L "$dir" ] || return 1
    LC_ALL=C awk -F'\t' -v dir="$dir" "$BUCKET_AWK"'
        BEGIN { for (i=0;i<64;i++) file[i]=dir "/" i ".tsv" }
        !/^#/ && $1!="" && $2!="" {
            b=bucket($2)
            kind=(FILENAME==ARGV[1] ? ($3=="H"?"H":"S") : "C")
            print kind "\t" $2 "\t" $1 > file[b]
            count[b]++
        }
        END {
            for (i=0;i<64;i++) {
                print "#\t" (count[i]+0) > file[i]
                if (close(file[i])!=0) exit 1
            }
        }' "$CFG_APPMAP" "$CFG_CATEGORIES" || return 1
    printf 'v1\n' > "$dir/ready"
}

resolve_batch() {
    local dir="$STATE_DIR/catalog-v1"
    # Large batches already need most shards. Use the original direct scan
    # for those, and whenever the disposable index cannot be used.
    if [ "${2:-501}" -le 500 ] && [ -s "$STATE_DIR/catfp" ] &&
       { [ -s "$dir/ready" ] || build_catalog_index "$dir"; }; then
        resolve_rules "$1" "$dir" && return 0
        rm -f "$dir/ready"
    fi
    resolve_rules "$1" ""
}

resolve_rules() {
    LC_ALL=C awk -v appmap="$CFG_APPMAP" -v catmap="$CFG_CATEGORIES" -v hosts="$1" -v dir="$2" '
    # The registrable domain: the fallback label when a host name is in neither
    # table.  A small public-suffix list is enough for that.
    '"$SITE_AWK$BUCKET_AWK"'
    function load_shard(path,    line,row,n,done,fields) {
        while ((getline line < path)>0) {
            if (done) return 0
            fields=split(line,row,"\t")
            if (fields==2 && row[1]=="#" && row[2]==(n+0)) {
                done=1
                continue
            }
            if (fields!=3 || row[1]!~/^[HSC]$/ || row[2]=="" || row[3]=="") return 0
            n++
            if (!(row[2] in wanted)) continue
            if (row[1]=="H") ahost[row[2]]=row[3]
            else if (row[1]=="S") asuf[row[2]]=row[3]
            else csuf[row[2]]=row[3]
        }
        close(path)
        return done
    }
    # Longest suffix that the table knows, walking one label at a time.  This is
    # what keeps the lookup O(labels) instead of a scan over every key.
    function longest(h, tab,   s, i) {
        s = h
        if (s in tab) return tab[s]
        while ((i = index(s, ".")) > 0) {
            s = substr(s, i + 1)
            if (s in tab) return tab[s]
        }
        return ""
    }
    BEGIN {
        # Keep only the requested host suffixes for small lookups. This
        # bounds the working set when a new connection needs its label now.
        while (nreq<=500 && (getline h < hosts)>0) {
            nreq++
            sub(/\r$/, "", h)
            while (h!="" && !(h in wanted)) {
                wanted[h]=1
                pos=index(h,".")
                if (!pos) break
                h=substr(h,pos+1)
            }
        }
        close(hosts)
        if (dir!="") {
            for (key in wanted) need[bucket(key)]=1
            # Never print a partial batch before a retry against the TSVs.
            for (b in need) if (!load_shard(dir "/" b ".tsv")) exit 1
        }
        while (dir=="" && (getline l < appmap) > 0) {
            if (l ~ /^#/ || l == "") continue
            split(l, f, "\t")
            if (nreq<=500 && !(f[2] in wanted)) continue
            if (f[1] == "" || f[2] == "") continue
            if (f[3] == "H") ahost[f[2]] = f[1]
            else             asuf[f[2]] = f[1]
        }
        close(appmap)
        while (dir=="" && (getline l < catmap) > 0) {
            if (l ~ /^#/ || l == "") continue
            split(l, f, "\t")
            if (nreq<=500 && !(f[2] in wanted)) continue
            if (f[1] != "" && f[2] != "") csuf[f[2]] = f[1]
        }
        close(catmap)
        while ((getline h < hosts) > 0) {
            sub(/\r$/, "", h)
            if (h == "") continue
            if (h in ahost)      { print h "\tapp\t" ahost[h]; continue }
            n = longest(h, asuf)
            if (n != "")         { print h "\tapp\t" n; continue }
            c = longest(h, csuf)
            if (c != "")         { print h "\tcat\t" c; continue }
            print h "\tsite\t" app_of(h)
        }
        close(hosts)
    }' /dev/null
}

# On overflow newhosts contains every current DNS name. Retain their known
# labels and those of still-pinned connections whose DNS record has expired.
# Compact only the lookup cache. The application ledger never gets pruned.
compact_names() {
    local map="$STATE_DIR/namemap.tsv" hosts="$STATE_DIR/newhosts.txt" pins= result kept
    [ ! -e "$STATE_DIR/pins.tsv" ] || pins="$STATE_DIR/pins.tsv"
    if [ "$1" = 0 ]; then : > "$hosts" || return 1; fi
    : > "$hosts.next" || return 1
    : > "$map.next" || return 1
    result=$(awk -F'\t' -v pins="$pins" -v hosts="$hosts" -v missing="$hosts.next" -v out="$map.next" '
        BEGIN {
            while ((rc=getline h < hosts)>0) wanted[h]=1
            close(hosts)
            if (rc<0) exit 1
            if (pins!="") {
                while ((rc=getline l < pins)>0) {
                    if (split(l,f,"\t")>=2 && f[2]!="" && f[2]!="-") wanted[f[2]]=1
                }
                close(pins)
                if (rc<0) exit 1
            }
        }
        ($1 in wanted) && $3!="" { print > out; known[$1]=1; kept++ }
        END {
            if (kept && close(out)!=0) exit 1
            while ((rc=getline h < hosts)>0) if (!(h in known)) { print h > missing; n++ }
            if (rc<0 || (n && close(missing)!=0)) exit 1
            printf "%d:%d\n", kept, n
        }' "$map") || return 1
    summary_uint "${result%%:*}" && summary_uint "${result#*:}" || return 1
    mv -f "$hosts.next" "$hosts" && mv -f "$map.next" "$map" || return 1
    pending=${result#*:}
    # Avoid rebuilding every tick when the working set itself exceeds 50k.
    kept=${result%%:*}
    NAME_LIMIT=$((kept + pending + 4096))
    [ "$NAME_LIMIT" -ge 50000 ] || NAME_LIMIT=50000
    [ "$NAME_LIMIT" -le 150000 ] || NAME_LIMIT=150000
}

# A catalogue replacement changes how a host is labelled, not the evidence
# binding it to a connection. Include pins even after their DNS TTL expired.
rebuild_names() {
    local fp="$1" count hosts="$STATE_DIR/newhosts.txt" map="$STATE_DIR/namemap.tsv"
    local pins="$STATE_DIR/pins.tsv" epoch="$STATE_DIR/epoch"
    [ -s "$pins" ] && [ -s "$epoch" ] || pins=/dev/null
    rm -f "$STATE_DIR/catalog-v1/ready" || return 1
    count=$(awk -F'\t' -v pins="$pins" -v epoch="$epoch" -v out="$hosts" '
        function include_host(h) {
            if (h!="" && h!="-" && !(h in seen)) {
                seen[h]=1; print h > out; count++
            }
        }
        BEGIN {
            if ((getline g < pins)>0 && g!="" && (getline current < epoch)>0 && g==current) {
                while ((rc=getline l < pins)>0) {
                    if (split(l,f,"\t")==3) include_host(f[2])
                }
                if (rc<0) exit 1
            }
            close(pins); close(epoch)
        }
        { include_host($2) }
        END {
            if (count && close(out)!=0) exit 1
            printf "%d", count
        }' "$STATE_DIR/dnsmap.tsv") || return 1
    : > "$map.next" || return 1
    if [ "$count" -gt 0 ]; then
        resolve_batch "$hosts" "$count" > "$map.next" || return 1
        [ "$(wc -l < "$map.next")" -eq "$count" ] || return 1
    fi
    [ "$(catalog_fingerprint)" = "$fp" ] || return 1
    printf '%s\n' "$fp" > "$STATE_DIR/catfp.next" &&
        mv -f "$map.next" "$map" && mv -f "$STATE_DIR/catfp.next" "$STATE_DIR/catfp" || return 1
    printf '0\n' > "$STATE_DIR/pending"
    printf '%s\n' "${SAMPLE_AT:-0}" > "$STATE_DIR/nmtime"
    rm -f "$STATE_DIR/resolve.now"
    log "catalogue updated, resolved $count current and pinned host names"
}

# Resolve the host names added since the last call.  Cheap when nothing is new,
# which is the common case: the catalogue is loaded only for a fresh host name.
resolve_names() {
    local fp previous= second= pending="${ROUND_NAMES:-}" count now last
    ROUND_NAMES=
    ROUND_DNS_LINES=
    if [ ! -s "$STATE_DIR/dnsmap.tsv" ] &&
       { [ ! -s "$STATE_DIR/pins.tsv" ] || [ ! -s "$STATE_DIR/epoch" ] ||
         [ ! -s "$STATE_DIR/flow.delta" ]; }; then
        ROUND_DNS_LINES=0
        printf '0\n' > "$STATE_DIR/pending"
        return 0
    fi
    # A replaced catalogue invalidates every cached answer, so start over.  The
    # whole known set is then re-resolved in a single batch.
    fp=$(catalog_fingerprint)
    if [ -r "$STATE_DIR/catfp" ]; then
        { IFS= read -r previous; IFS= read -r second; } < "$STATE_DIR/catfp" || :
        [ -z "$second" ] || previous="$previous
$second"
    fi
    if [ "$previous" != "$fp" ]; then
        ROUND_LABELS=
        NAME_LIMIT=50000
        rebuild_names "$fp"
        return $?
    fi
    if [ ! -s "$STATE_DIR/dnsmap.tsv" ]; then
        ROUND_DNS_LINES=0
        printf '0\n' > "$STATE_DIR/pending"
        return 0
    fi
    # A reset hint carries all current hosts, not just unresolved ones.
    # Re-scan only on invalidation or a missing/incomplete helper result.
    count=${pending#*:}
    count=${count#reset:}
    if [ "${pending#*:}" = "$pending" ] || ! summary_uint "${pending%%:*}" ||
       ! summary_uint "$count" ||
       { [ "$count" != 0 ] && [ ! -s "$STATE_DIR/newhosts.txt" ]; }; then
        ROUND_LABELS=
        : > "$STATE_DIR/newhosts.txt" || return 1
        pending=$(awk -F'\t' -v nm="$STATE_DIR/namemap.tsv" -v out="$STATE_DIR/newhosts.txt" -v limit="${NAME_LIMIT:-50000}" '
            BEGIN {
                while ((getline l < nm) > 0) {
                    if (++rows > limit) { reset=1; break }
                    sep=index(l,"\t")
                    h=sep ? substr(l,1,sep-1) : l
                    if (h != "") known[h] = 1
                }
                close(nm)
            }
            {
                h = $2
                sub(/\r$/, "", h)
                if (h != "" && h != "-" && (reset || !(h in known)) && !(h in got)) {
                    got[h] = 1; print h > out; count++
                }
            }
            END {
                if (count && close(out)!=0) exit 1
                printf "%d:%s%d",NR,(reset ? "reset:" : ""),count
            }' "$STATE_DIR/dnsmap.tsv" 2>/dev/null) || return 1
    fi
    ROUND_DNS_LINES=${pending%%:*}
    pending=${pending#*:}
    case "$pending" in
        reset:*)
            ROUND_LABELS=
            compact_names "${pending#*:}" || return 1
            printf '0\n' > "$STATE_DIR/nmtime"
            ;;
    esac
    if [ "$pending" -gt 0 ]; then
        now=$(date +%s 2>/dev/null || echo 0)
        last=
        IFS= read -r last 2>/dev/null < "$STATE_DIR/nmtime" || :
        case "$last" in ''|*[!0-9]*) last=0 ;; esac
        # Batch idle names, but classify a short connection in its own scan.
        if [ ! -f "$STATE_DIR/resolve.now" ] &&
           [ "$pending" -lt 500 ] && [ "$now" -ge "$last" ] &&
           [ $((now - last)) -lt "$CFG_RESOLVE" ] && ! active_name; then
            printf '%s\n' "$pending" > "$STATE_DIR/pending"
            return 0
        fi
        rm -f "$STATE_DIR/resolve.now"
        resolve_batch "$STATE_DIR/newhosts.txt" "$pending" >> "$STATE_DIR/namemap.tsv" 2>/dev/null || return 1
        printf '%s\n' "$now" > "$STATE_DIR/nmtime.new" && mv -f "$STATE_DIR/nmtime.new" "$STATE_DIR/nmtime"
    fi
    printf '0\n' > "$STATE_DIR/pending"

    return 0
}

# ---------------------------------------------------------------- conntrack deltas
# A comparison scan bills only the reference result. Both readers see the
# exact same live table and closed prefix, including simultaneous closes.
scan_connections() {
    local mode= native_report=
    if [ "${TRAFFIC_NATIVE:-1}" = 1 ] && [ -n "$recent" ] &&
       [ -x "$SELF_DIR/connections" ] && [ -s "$STATE_DIR/flow.state" ] &&
       [ "${NATIVE_MODE:-compare}" != disabled ]; then
        if [ "${NATIVE_SKIP:-0}" -gt 0 ]; then
            NATIVE_SKIP=$((NATIVE_SKIP - 1))
        elif native_report=$("$SELF_DIR/connections" "$STATE_DIR" "$CT" "$recent" "$now" "$mono" \
                "$CFG_INTERVAL" "$contiguous" "$CFG_LAN4" "$CFG_LAN6" "$CFG_VETO4" "$CFG_VETO6" \
                "$CFG_SELF" "${NATIVE_MODE:-compare}"); then
            if [ "${NATIVE_MODE:-compare}" = run ]; then
                CT_NEW_CPS=$native_report
                # Recheck on a fresh shared snapshot after long uptimes.
                NATIVE_LEFT=$((NATIVE_LEFT - 1))
                if [ "$NATIVE_LEFT" -le 0 ]; then NATIVE_MODE=compare; fi
                return 0
            fi
            mode=compare
            recent="$STATE_DIR/native.recent"
            set -- "$STATE_DIR/native.live" "$recent"
        else
            # A legacy or unsupported snapshot should not cost two scans
            # every round. The reference reader always owns recovery.
            NATIVE_SKIP=6
            clear_native
            rm -f "$STATE_DIR/flow.sources" "$STATE_DIR/flow.new" "$STATE_DIR/flow.delta" \
                "$STATE_DIR/conntrack.json.new" || return 1
        fi
    fi
    CT_NEW_CPS=$(awk -v state="$STATE_DIR/flow.state" -v delta="$STATE_DIR/flow.delta" \
        -v sources="$STATE_DIR/flow.sources" -v newst="$STATE_DIR/flow.new" -v status="$STATE_DIR/conntrack.json.new" \
        -v at="$now" -v mono="${mono:-0}" -v lan4="$CFG_LAN4" -v veto4="$CFG_VETO4" -v lan6="$CFG_LAN6" -v veto6="$CFG_VETO6" \
        -v recent="$recent" -v contiguous="$contiguous" -v poll_interval="$CFG_INTERVAL" -v report_rows=1 \
        -v selfip="$CFG_SELF" -f "$SELF_DIR/lan6.awk" -f "$SELF_DIR/connections.awk" "$@") || {
            [ -z "$mode" ] || clear_native
            return 1
        }
    if [ "$mode" = compare ]; then
        if [ ! -s "$STATE_DIR/flow.delta" ] && [ ! -s "$STATE_DIR/native.delta" ]; then
            NATIVE_SKIP=3
        elif [ "$native_report" = "$CT_NEW_CPS" ] &&
             timeout 3 python3 -BS "$SELF_DIR/worker.py" --compare "$STATE_DIR"; then
            NATIVE_MODE=run
            NATIVE_LEFT=4096
            log "native connection accounting matched the reference snapshot"
        else
            NATIVE_MODE=disabled
            log "native comparison failed, retaining AWK until restart"
        fi
        clear_native
    fi
    return 0
}

clear_native() {
    rm -f "$STATE_DIR/native.live" "$STATE_DIR/native.recent" "$STATE_DIR/native.state" \
        "$STATE_DIR/native.delta" "$STATE_DIR/native.sources" "$STATE_DIR/native.json"
}

poll_ct() {
    local now mono closed recent= contiguous=${CT_CONTIGUOUS:-0}
    CT_CONTIGUOUS=0
    WINDOW_OK=0
    CT_NEW_CPS=
    ROUND_FLOW_LINES=
    CT_SOURCE_TICK=
    now=${1:-$(date +%s)}
    mono=0
    if peak_clock; then
        mono=$live_ms
    elif [ ! -r "$SELF_DIR/live-watch.sh" ]; then
        mono=$(awk '{ printf "%.0f", $1*1000; exit }' "${TRAFFIC_PROC_UPTIME:-/proc/uptime}" 2>/dev/null)
    fi
    closed=${TRAFFIC_CT_CLOSED:-/proc/net/nf_conntrack_closed}
    # The recent view is ordered newest first. Keep the legacy reader for
    # older firmware and explicit input overrides.
    if [ -z "${TRAFFIC_CT_CLOSED:-}" ] && [ "$CT" = /proc/net/nf_conntrack ] &&
       [ -r /proc/net/nf_conntrack_closed_recent ]; then
        recent=/proc/net/nf_conntrack_closed_recent
        closed=$recent
    fi
    rm -f "$STATE_DIR/flow.sources" "$STATE_DIR/flow.new" "$STATE_DIR/flow.delta" "$STATE_DIR/conntrack.json.new"
    # An applied delta remains readable for diagnostics. Only the next
    # poll can retire its claim, after unlinking the old input.
    [ ! -e "$STATE_DIR/flow.delta" ] && rm -f "$STATE_DIR/flow.applied" || return 1
    if [ ! -r "$CT" ]; then
        printf '{"available":false,"coverage":"conntrack_unavailable","sampled_at":%s}\n' "$now" > "$STATE_DIR/conntrack.json.new" &&
            mv -f "$STATE_DIR/conntrack.json.new" "$STATE_DIR/conntrack.json"
        return 1
    fi
    set -- "$CT"
    [ ! -r "$closed" ] || set -- "$@" "$closed"
    if scan_connections "$@" &&
       mv -f "$STATE_DIR/flow.new" "$STATE_DIR/flow.state"; then
        case "$CT_NEW_CPS" in
            *:*) ROUND_FLOW_LINES=${CT_NEW_CPS%%:*}; CT_NEW_CPS=${CT_NEW_CPS#*:} ;;
        esac
        CT_CONTIGUOUS=1
        CT_SOURCE_TICK=$mono
        WINDOW_OK=1
    else
        # Never classify a delta if the next scan will reuse its baseline.
        CT_NEW_CPS=
        rm -f "$STATE_DIR/flow.sources" "$STATE_DIR/flow.new" "$STATE_DIR/flow.delta"
        printf '{"available":false,"coverage":"incomplete_snapshot","sampled_at":%s}\n' "$now" > "$STATE_DIR/conntrack.json.new"
    fi
    if [ ! -f "$STATE_DIR/conntrack.json.new" ] || ! mv -f "$STATE_DIR/conntrack.json.new" "$STATE_DIR/conntrack.json"; then
        WINDOW_OK=0
    fi
}

poll_alerts() {
    local sample events="$STATE_DIR/alerts.events" message
    ALERT_SAMPLE=
    : > "$events" || return
    if sample=$(LC_ALL=C awk -v state="$STATE_DIR/alerts.state" -v next_state="$STATE_DIR/alerts.next" \
        -v events="$events" -v dev="$WAN_IF" -v ifindex="${TRAFFIC_SYS_CLASS_NET:-/sys/class/net}/$WAN_IF/ifindex" \
        -v netdev="$PROC_NET_DEV" -v uptime="${TRAFFIC_PROC_UPTIME:-/proc/uptime}" \
        -v new_cps="$CT_NEW_CPS" -v interval="$CFG_INTERVAL" -v hold="$CFG_ALERT_SECONDS" \
        -v pps_limit="$CFG_ALERT_PPS" -v cps_limit="$CFG_ALERT_CPS" -v drop_limit="$CFG_ALERT_DROPS" \
        -f "$SELF_DIR/alerts.awk") && mv -f "$STATE_DIR/alerts.next" "$STATE_DIR/alerts.state"; then
        ALERT_SAMPLE=$sample
        while IFS= read -r message; do log "$message"; done < "$events"
    fi
}

collect_npu() {
    [ -r "$SELF_DIR/live-watch.sh" ] || return 0
    . "$SELF_DIR/live-watch.sh"
    live_watched || return 0
    [ -x /usr/bin/mtk-tops-status ] || return 0
    "$SELF_DIR/npu-cache" "$STATE_DIR" /usr/bin/mtk-tops-status collect 9>&- 2>/dev/null || :
}

# ---------------------------------------------------------------- per-host accounting
# A byte counter per client, in the spirit of wrtbwmon: the router counts what
# each host really sends and receives, with no dependence on DNS, on the
# conntrack table or on nf_conntrack_acct being on.
#
# wrtbwmon counts in the FORWARD chain (RRDIPT_FORWARD in its readDB.awk).  That
# is the one hook this deployment cannot use.  passwall keeps its own nft table
# whose base chains are prerouting and output only (see gen_nft_tables in its
# nftables.sh), and every proxied connection ends in "tproxy to :port" or
# "redirect to :port", both of which hand it to a local socket.  Proxied client
# traffic therefore travels PREROUTING to INPUT and never reaches FORWARD, so a
# FORWARD counter would miss the bulk of what we want to measure - and AdGuard
# Home DNS is redirected out of PREROUTING in exactly the same way.
# (wrtbwmon's readDB.awk is also gawk-only: it dispatches on ARGIND, which
# busybox awk does not have, so on this target it would do nothing at all and
# report nothing.)
#
# The two hooks a packet from or to a LAN client crosses exactly once are:
#
#   upload    prerouting  priority raw   iifname <lan>  ip saddr <client>
#   download  postrouting priority 101   oifname <lan>  ip daddr <client>
#
# Upload is matched by source and download by destination, and no packet matches
# both, so a directly routed download is not counted twice.  Filtering on the
# LAN interface keeps the proxy own sockets out of it, since those leave by the
# WAN device.  The download hook has to be postrouting rather than prerouting:
# the download half of a proxied connection is produced by a local socket and
# leaves through OUTPUT, so it never appears in prerouting at all.
#
# One nft rule per client and direction is used, because a rule counter works on
# every nftables in this tree whereas per-element map counters do not.  The rule
# set is rebuilt only when the set of clients changes, and the counters are read
# before any rebuild, so rebuilding does not lose the round.
ACCT_TABLE=${ACCT_TABLE:-inet traffic_acct}

# replaced by the Makefile at build time, so the page can show which collector
# is running rather than making someone read the file on the router
COLLECTOR_VERSION=dev

acct_available() { command -v nft >/dev/null 2>&1; }

# Every nft call is bounded.  nft takes the nftables lock, and any other writer
# holding it - a firewall reload, passwall reconfiguring itself - would otherwise
# block this call forever and freeze the whole collector loop with it.  That
# failure looks like a page that never updates, with nothing in the log, which is
# the worst way to fail; a bounded call turns it into a plain failure that the
# fallback already handles.
nft_run() {
    if command -v timeout >/dev/null 2>&1; then
        timeout "${NFT_TIMEOUT:-5}" nft "$@" 9>&-
    else
        nft "$@"
    fi
}

# The LAN device: what separates client traffic from the proxy own.
detect_lan_dev() {
    local br
    br=$($UCI -q get network.lan.device 2>/dev/null)
    [ -n "$br" ] || br=br-lan
    printf '%s\n' "$br"
}

# Report, once per distinct reason, that the counters are unavailable.  The page
# reads this from the snapshot, so a silent fallback does not look like a
# working collector with suspiciously low numbers.
acct_off() {
    [ "$(sed -n '1p' "$STATE_DIR/acct.off" 2>/dev/null)" = "$1" ] && return 0
    printf '%s\n' "$1" > "$STATE_DIR/acct.off"
    log "per-host accounting off: $1"
}

# The hosts to count: every neighbour the kernel has on the LAN.  A failed or
# incomplete entry is not a client, and the MAC check keeps junk out of the
# rule set.
CFG_ARPFILE=${TRAFFIC_ARPFILE:-/proc/net/arp}

acct_hosts() {
    local host
    for host in $ARP4_HOSTS; do printf '%s\n' "$host"; done
    if [ -n "$NEIGH6_SNAPSHOT" ] && [ "$CFG_VETO6" != all ]; then
        printf '%s\n' "$NEIGH6_SNAPSHOT" | awk -v dev="${ROUND_LAN_DEV:-$(detect_lan_dev)}" -v lan6="$CFG_LAN6" -v veto6="$CFG_VETO6" -v own=" $CFG_SELF " "$LAN6_AWK"'
            $2=="dev" && $3==dev && / lladdr / && !/FAILED|INCOMPLETE/ {
                a=full6($1)
                if (lan(a) && !index(own," " a " ")) print $1
            }'
    fi
}

# Keep the counting rules in step with the clients, without rebuilding them.
#
# A rule is added for a client that does not have one yet, and rules are left
# alone otherwise.  The earlier version flushed and rebuilt the whole set
# whenever the neighbour list changed, and that is expensive in a way that is
# easy to miss: flushing resets every counter, so the traffic of the interval in
# which the rebuild happens is not counted at all.  Neighbour entries expire
# when a device goes quiet and come back when it speaks again, so on any real
# network that rebuild happened often, and each one silently dropped one sample
# worth of traffic for every client.
#
# Not deleting rules for hosts that have gone quiet is deliberate: the counters
# stay where they were, so a device that returns continues from its old value
# instead of starting over.
#
# The set is rebuilt from scratch only when it has to be - the table is gone (a
# firewall reload flushes the whole ruleset), the LAN device changed, or the
# rule set has grown past what a home network can plausibly need.
ACCT_MAX_HOSTS=${ACCT_MAX_HOSTS:-300}

acct_sync() {
    local lan hosts known h n family
    lan=${ROUND_LAN_DEV:-$(detect_lan_dev)}
    [ -n "$lan" ] || return 1
    hosts=$(acct_hosts | sort -u | tr '\n' ' ')
    known=$(cat "$STATE_DIR/acct.hosts" 2>/dev/null)

    n=$(printf '%s\n' "$known" | wc -w)
    if [ "$lan" != "$(cat "$STATE_DIR/acct.dev" 2>/dev/null)" ] ||
       [ "$n" -gt "$ACCT_MAX_HOSTS" ] ||
       ! nft_run list chain $ACCT_TABLE pre >/dev/null 2>&1 ||
       ! nft_run list chain $ACCT_TABLE post >/dev/null 2>&1; then
        known=""
        rm -f "$STATE_DIR/acct.dev"
        nft_run add table $ACCT_TABLE 2>/dev/null
        nft_run add chain $ACCT_TABLE pre '{ type filter hook prerouting priority raw; policy accept; }' 2>/dev/null
        nft_run add chain $ACCT_TABLE post '{ type filter hook postrouting priority 101; policy accept; }' 2>/dev/null
        nft_run list chain $ACCT_TABLE pre >/dev/null 2>&1 || return 1
        nft_run list chain $ACCT_TABLE post >/dev/null 2>&1 || return 1
        nft_run flush chain $ACCT_TABLE pre 2>/dev/null || return 1
        nft_run flush chain $ACCT_TABLE post 2>/dev/null || return 1
        # the counters just went back to zero, so the baseline has to go too
        rm -f "$STATE_DIR/acct.abs"
        printf '%s\n' "$lan" > "$STATE_DIR/acct.dev"
    fi

    for h in $hosts; do
        case " $known " in *" $h "*) continue ;; esac
        case "$h" in *:*) family=ip6 ;; *) family=ip ;; esac
        # Force a clean rebuild after a partial pair, never duplicate a rule.
        if ! nft_run add rule $ACCT_TABLE pre iifname "$lan" "$family" saddr "$h" counter 2>/dev/null ||
           ! nft_run add rule $ACCT_TABLE post oifname "$lan" "$family" daddr "$h" counter 2>/dev/null; then
            rm -f "$STATE_DIR/acct.dev"
            return 1
        fi
        known="$known $h"
    done
    printf '%s\n' "$known" > "$STATE_DIR/acct.hosts"
    return 0
}

# Print "<address> <TAB> <bytes>" for every counting rule in one chain.  The
# field order is searched rather than assumed, so it survives nft print changes.
acct_read() {
    local snapshot
    # A failed nft call can still print part of a chain. Check its status
    # before parsing; a pipe to awk would hide the error and lose the baseline
    # for the missing direction, crediting its whole counter on the next read.
    snapshot=$(nft_run list chain $ACCT_TABLE "$1" 2>/dev/null) || return 1
    printf '%s\n' "$snapshot" | awk '
        {
            a = ""; b = ""
            for (i = 1; i <= NF; i++) {
                if ($i == "saddr" || $i == "daddr") a = $(i + 1)
                else if ($i == "bytes") b = $(i + 1)
            }
            if (a == "") next
            if (b !~ /^[0-9]+$/ || seen[a]++) exit 1
            print a "\t" b
        }'
}

# Publish what the one-second sampler needs, so that it does not have to work
# any of it out for itself.  The LAN prefixes come from the same detection this
# script uses, and SOURCE names the counter layer that is authoritative on this
# router: with flow offloading on, the nft counters miss almost everything
# (measured here at 2.05 MiB against 535 MiB across br-lan for the same period),
# so a sampler that guessed would publish a number that disagrees with the total
# sitting next to it on the same page.  A second copy of this decision is
# exactly how the icon normaliser drifted away from the icon generator and
# started choosing the wrong marks.
publish_live_env() {
    local src
    if [ "$ACCT_ON" = "1" ]; then src=nft; else src=conntrack; fi
    {
        printf 'LAN4=%s\n' "$CFG_LAN4"
        printf 'VETO4=%s\n' "$CFG_VETO4"
        printf 'LAN6=%s\n' "$CFG_LAN6"
        printf 'VETO6=%s\n' "$CFG_VETO6"
        printf 'SELF=%s\n' "$CFG_SELF"
        printf 'SOURCE=%s\n' "$src"
        printf 'TABLE=%s\n' "$ACCT_TABLE"
        # The device the one-second sampler measures.  It publishes total
        # throughput rather than attribution, and the interface counters are the
        # only source for that which survives flow offloading - the same reason
        # the series comes from here.
        printf 'WAN_IF=%s\n' "$WAN_IF"
    } > "$STATE_DIR/live.env.new" 2>/dev/null &&
        mv -f "$STATE_DIR/live.env.new" "$STATE_DIR/live.env"
    # A placeholder, so that "the file is not there" can never again be confused
    # with "nothing has been sampled yet".  After the first round the file always
    # exists and ready says whether a real sample has landed; the absence of the
    # file was what made a page that simply was not asking look like a broken
    # meter.
    [ -s "$STATE_DIR/live.json" ] ||
        printf '{"ready":0,"bps_down":0,"bps_up":0,"source":""}\n' > "$STATE_DIR/live.json" 2>/dev/null
    return 0
}

# The MTK PPE can offload independently of the firewall flowtable. A loaded
# module alone says nothing about whether it writes counters into conntrack.
hnat_accounting() {
    local file=${TRAFFIC_HNAT_ACCOUNTING:-/sys/kernel/debug/hnat/accounting}
    [ -r "$file" ] && [ -r "$CT" ] || return 1
    awk '
        /^experimental_enabled=1$/ { enabled=1 }
        /(^| )poll_enabled=/ { status=1; active=($0 ~ /(^| )poll_enabled=1( |$)/) }
        /(^| )ct_written_bytes=[1-9]/ { written=1 }
        END { exit !(enabled && (status ? active : written)) }
    ' "$file" 2>/dev/null
}

# During a CT gap the old direction mask is also our undo record. The
# same-directory rename of clients.new is the commit point. Resolve any
# interrupted attempt before reusing clients.new or advancing CT again.
recover_client_commit() {
    local undo="$STATE_DIR/acct.undo"
    [ -f "$undo" ] || return 0
    if [ -f "$STATE_DIR/clients.new" ]; then
        # acct.abs may already have advanced. Never replay it over CT.
        : > "$STATE_DIR/acct.rebase" || return 1
        if [ ! -s "$undo" ]; then
            rm -f "$STATE_DIR/acct.ct-overlap" || return 1
        elif [ ! -f "$STATE_DIR/acct.ct-overlap.new" ]; then
            mv -f "$undo" "$STATE_DIR/acct.ct-overlap" || return 1
            return 0
        fi
    fi
    rm -f "$undo"
}

# Turn the absolute counters into this round deltas and accumulate them per
# client.  A counter that went backwards means the rules were rebuilt (a
# firewall reload wipes our table), so the new value is used as the delta.
account_clients() {
    local was_fallback=0
    [ ! -e "$STATE_DIR/acct.rebase" ] || was_fallback=1
    if ! read_client_counters; then
        acct_off "could not commit client counters"
        recover_client_commit || exit 1
    fi
    if [ "$ACCT_ON" = 0 ] && [ "$was_fallback" = 0 ]; then
        : > "$STATE_DIR/acct.rebase" || exit 1
    fi
}

read_client_counters() {
    local m off offh counters
    ACCT_ON=0
    # Which layer produces the client totals is decided here, not only by the
    # config, because the config cannot know what the firewall is doing.  Flow
    # offloading hands established forwarded flows to a fast path that bypasses
    # the netfilter hooks the nft counters hang on, so with it on those counters
    # miss nearly everything a client sends - measured on a real router, 2.05 MiB
    # counted against 535 MiB across br-lan for the same period - while conntrack
    # accounting still records it.  That is also why the totals looked wrong on a
    # router whose firewall has offloading on, which is the common default.
    #
    # Auto follows the firewall and active PPE accounting. Explicit
    # nft accounting applies only while it can cover every client bridge.
    off=$("$UCI" -q get 'firewall.@defaults[0].flow_offloading' 2>/dev/null)
    offh=
    [ "$off" = "1" ] || offh=$("$UCI" -q get 'firewall.@defaults[0].flow_offloading_hw' 2>/dev/null)
    if [ "$off" = "1" ] || [ "$offh" = "1" ] || hnat_accounting; then ACCT_OFFLOAD=1; else ACCT_OFFLOAD=0; fi
    local accounting="${TRAFFIC_ACCOUNTING:-${ROUND_ACCT:-}}"
    [ -n "${ROUND_OPTIONS:-}" ] || accounting=$(uci_get accounting)
    case "$accounting" in
        0) CFG_ACCT=0 ;;
        1) CFG_ACCT=1 ;;
        *) if [ "$ACCT_OFFLOAD" = "1" ]; then CFG_ACCT=0; else CFG_ACCT=1; fi ;;
    esac
    # nft counters only see the primary bridge. Use one CT ledger for
    # both, including hardware bytes already credited by the driver.
    [ -z "$VLAN_DEV" ] || CFG_ACCT=0
    if [ "$CFG_ACCT" != "1" ]; then
        [ ! -e "$STATE_DIR/acct.off" ] || rm -f "$STATE_DIR/acct.off"
        return 0
    fi
    acct_available || { acct_off "nft is not installed"; return 0; }
    acct_sync || { acct_off "the counter table could not be set up"; return 0; }
    printf '' > "$STATE_DIR/acct.new" || return 1
    for m in pre post; do
        if ! counters=$(acct_read "$m"); then
            # Both directions form one snapshot. Keep the previous absolute
            # and cumulative files intact until a complete read succeeds.
            rm -f "$STATE_DIR/acct.new"
            acct_off "the counter snapshot could not be read"
            return 0
        fi
        printf '%s\n' "$counters" | awk -v m="$m" -F'\t' 'NF == 2 { print m "\t" $1 "\t" $2 }' >> "$STATE_DIR/acct.new" || return 1
    done
    # Rebase on return to nft. Let classify() account the transition round
    # from conntrack too, as nft spans the entire previous outage.
    rm -f "$STATE_DIR/acct.off"
    if [ -f "$STATE_DIR/acct.rebase" ]; then
        mv -f "$STATE_DIR/acct.new" "$STATE_DIR/acct.abs" || return 1
        rm -f "$STATE_DIR/acct.rebase"
        return 0
    fi
    printf '' > "$STATE_DIR/acct_delta.tsv" || return 1
    printf '' > "$STATE_DIR/acct.total.new" || return 1

    awk -F'\t' -v abs="$STATE_DIR/acct.abs" -v cum="$STATE_DIR/acct.tsv" \
        -v nextcum="$STATE_DIR/acct.total.new" -v dl="$STATE_DIR/acct_delta.tsv" \
        -v lan4="$CFG_LAN4" -v veto4="$CFG_VETO4" -v lan6="$CFG_LAN6" -v veto6="$CFG_VETO6" -v own=" $CFG_SELF " "$LAN6_AWK"'
        BEGIN {
            while ((getline l < abs) > 0) { split(l, f, "\t"); old[f[1] "|" f[2]] = f[3] + 0 }
            close(abs)
            while ((getline l < cum) > 0) {
                split(l, f, "\t")
                td[f[1]] = f[2] + 0; tu[f[1]] = f[3] + 0
            }
            close(cum)
        }
        {
            # Advance absolute baselines even for retired nft rules.
            client=index($2,":") ? full6($2) : $2
            if (!lan(client) || index(own," " client " ")) next
            b = $3 + 0
            d = b - old[$1 "|" $2]
            if (d < 0) d = b
            # Use the CT spelling for the shared client and overlap ledgers.
            if ($1 == "pre") up[client] += d; else down[client] += d
            seen[client] = 1
        }
        END {
            for (ip in seen) {
                td[ip] += down[ip]; tu[ip] += up[ip]
                if (down[ip] + up[ip] > 0) printf "%s\t%.0f\t%.0f\n", ip, down[ip], up[ip] > dl
            }
            for (ip in td) printf "%s\t%.0f\t%.0f\n", ip, td[ip], tu[ip] > nextcum
        }' "$STATE_DIR/acct.new" 2>/dev/null || return 1
    # One monotonically increasing client ledger across nft/conntrack
    # changes. Merge only this round, never replace history with nft totals.
    awk -F'\t' -v old="$STATE_DIR/clients.tsv" '
        BEGIN {
            while ((getline l < old) > 0) {
                split(l, f, "\t"); total[f[1]]=f[2]+0
                down[f[1]]=f[3]+0; up[f[1]]=f[4]+0
            }
            close(old)
        }
        { total[$1]+=$2+$3; down[$1]+=$2; up[$1]+=$3 }
        END { for (ip in total) if (total[ip]>0)
            printf "%s\t%.0f\t%.0f\t%.0f\n", ip, total[ip], down[ip], up[ip] }
    ' "$STATE_DIR/acct_delta.tsv" > "$STATE_DIR/clients.new" || return 1
    # A later CT snapshot can span several nft rounds. Remember the
    # directions already billed, even if the collector restarts in the gap.
    if [ "${CT_CONTIGUOUS:-0}" != 1 ] && [ -s "$STATE_DIR/acct_delta.tsv" ]; then
        local guard="$STATE_DIR/acct.ct-overlap"
        [ -e "$guard" ] || : > "$guard" || return 1
        awk -F'\t' '
            $2 > 0 { down[$1]=1 }
            $3 > 0 { up[$1]=1 }
            { seen[$1]=1 }
            END { for (ip in seen) print ip "\t" down[ip]+0 "\t" up[ip]+0 }
        ' "$guard" "$STATE_DIR/acct_delta.tsv" > "$guard.new" || return 1
        # Keep earlier clients and directions if any later rename fails.
        cp "$guard" "$STATE_DIR/acct.undo.new" &&
            mv -f "$STATE_DIR/acct.undo.new" "$STATE_DIR/acct.undo" || return 1
        mv -f "$guard.new" "$guard" || return 1
    fi
    mv -f "$STATE_DIR/acct.new" "$STATE_DIR/acct.abs" || return 1
    mv -f "$STATE_DIR/clients.new" "$STATE_DIR/clients.tsv" || return 1
    # Once billed, never fall back to CT on a cleanup error.
    if [ -f "$STATE_DIR/acct.undo" ]; then
        rm -f "$STATE_DIR/acct.undo" || exit 1
    fi
    ACCT_ON=1
    # A failed diagnostic update must never switch billing back to CT.
    mv -f "$STATE_DIR/acct.total.new" "$STATE_DIR/acct.tsv" ||
        log "could not publish nft summary"
    return 0
}

# ------------------------------------------------------- WAN interface counters
# Everything the attribution layer reports is a subset of the traffic, and on a
# firewall that offloads it is a small one.  Established forwarded flows are
# handed to a fast path that sits below the netfilter hooks the nft counters hang
# on and below the point where conntrack accounts a flow's bytes, so both layers
# only ever see the flows that did not take that path.  Measured on a real
# router: conntrack recorded 147 MiB while the WAN device carried 2579 MiB over
# the same window, i.e. 5.7%.  Turning the hardware offload off did not help
# (208 MiB against 3063 MiB) because the software flowtable bypasses the same
# hooks - which is why this cannot be fixed by telling the user to change a
# firewall setting, and why the previous fallback from the nft counters to
# conntrack, taken when offloading was detected, improved nothing at all.
#
# /proc/net/dev is maintained by the driver underneath that fast path, so it is
# the one number that stays right whether or not the firewall offloads.  It
# cannot say which application the traffic belonged to - that is what the
# attribution is for - so the two are published side by side: the interface
# counters are the total, and the attribution is a share of it.
iface_stat() {
    # "<rx_bytes> <tx_bytes>" for a device, or nothing when it is not there.
    # One line, because default field splitting does the work: awk drops the
    # leading blanks of a /proc/net/dev row and splits on runs of whitespace, so
    # $1 is "eth2:" and $2 / $10 are the two byte counters.
    awk -v d="$1:" '$1 == d { print $2 " " $10; exit }' "$PROC_NET_DEV" 2>/dev/null
}

# The default route names the device that carries the traffic.  Read from
# /proc/net/route rather than by running "ip route": this costs one process per
# round on the path that has to stay cheap, and the parse is exact.  An explicit
# setting wins over the guess, because a guess that cannot be overridden is worse
# than no guess at all.
# A bridge's own counters do not see the frames the forwarding fast path moves.
# Measured on the router this was written for: br-wan read 33.5 GiB received
# against the member port's 100.1 GiB, and 1.0 GiB sent against 14.0 GiB - so
# measuring the bridge under-reports by 3x in one direction and 13x in the other.
# OpenWrt bridges the WAN by default (the route names br-wan), which means the
# default was wrong on every such router and the only cure was a setting nobody
# knows to make.  When the device the route names turns out to be a bridge, the
# member port that has carried the most is the device actually moving traffic.
#
# The busiest member is chosen on cumulative bytes, not on this round's delta:
# during a download the LAN-side port mirrors the same traffic, and a per-round
# comparison could pick it and then keep switching between the two.
bridge_member() {
    local base=${TRAFFIC_SYS_NET:-${TRAFFIC_SYS_CLASS_NET:-/sys/class/net}} m st rd tu v best= bestv=0

    [ -d "$base/$1/brif" ] || return 1
    for m in "$base/$1/brif"/*; do
        [ -e "$m" ] || continue
        m=${m##*/}
        st=$(iface_stat "$m")
        [ -n "$st" ] || continue
        read -r rd tu <<EOF
$st
EOF
        case "$rd" in ''|*[!0-9]*) continue ;; esac
        case "$tu" in ''|*[!0-9]*) tu=0 ;; esac
        v=$((rd + tu))
        if [ -z "$best" ] || [ "$v" -gt "$bestv" ]; then best=$m; bestv=$v; fi
    done
    [ -n "$best" ] || return 1
    printf '%s\n' "$best"
}

wan_if() {
    local d m
    WAN_IF=
    d=${TRAFFIC_WAN_IF:-${ROUND_WAN:-}}
    [ -n "${ROUND_OPTIONS:-}" ] || d=$(uci_get wan_if)
    if [ -n "$d" ]; then
        case "$d" in *@*) d=${d##*@} ;; esac
        case "$d" in ''|lo|*[!a-zA-Z0-9_.:-]*) return 1 ;; esac
        # iface_account reads the selected device between two ifindex checks.
        WAN_IF=$d
        return 0
    fi

    # Only usable default routes. RTF_UP is bit 0, RTF_REJECT bit 9.
    [ -r "$PROC_NET_ROUTE" ] &&
        d=$(awk '$1!="lo" && $2=="00000000" && $8=="00000000" &&
                 $4~/[13579bBdDfF]$/ && $4!~/[2367abABefEF]..$/ &&
                 (!dev || $7+0<metric) { dev=$1; metric=$7+0 }
                 END { print dev }' "$PROC_NET_ROUTE" 2>/dev/null)
    if [ -z "$d" ] && [ -r "$PROC_NET_ROUTE6" ]; then
        # IPv6 metrics are fixed-width hex. Force lexical comparison.
        d=$(awk 'length($1)==32 && $1~/^0+$/ && $2=="00" && $10!="lo" &&
                 $9~/[13579bBdDfF]$/ && $9!~/[2367abABefEF]..$/ &&
                 (!dev || "x" tolower($6)<metric) { dev=$10; metric="x" tolower($6) }
                 END { print dev }' "$PROC_NET_ROUTE6" 2>/dev/null)
    fi
    if [ -z "$d" ]; then
        d=$("$UCI" -q get network.wan.device 2>/dev/null)
        case "$d" in *@*) d=${d##*@} ;; esac
    fi
    # Only a name that /proc/net/dev knows can be measured.  Anything else has to
    # leave WAN_IF empty, so that the page falls back to the attributed numbers
    # instead of being handed a total of zero.
    case "$d" in ''|lo|*[!a-zA-Z0-9_.:-]*) return 1 ;; esac
    # Only a bridge needs an extra check before selecting its busiest port.
    if [ -d "${TRAFFIC_SYS_NET:-${TRAFFIC_SYS_CLASS_NET:-/sys/class/net}}/$d/brif" ]; then
        [ -n "$(iface_stat "$d")" ] || return 1
        m=$(bridge_member "$d")
        [ -n "$m" ] && d=$m
    fi
    WAN_IF=$d
}

# Fold the device counters into this session's totals.  Three files, all in RAM:
#   wan.abs    the absolute reading the next delta is measured against
#   wan.tsv    this session's cumulative <down>/<up>
#   wan.delta  this round's increment, which is what the series is built from
iface_account() {
    local raw nd nu pd pu td tu cd cu prev= idx= after= path
    local base=${TRAFFIC_SYS_CLASS_NET:-${TRAFFIC_SYS_NET:-/sys/class/net}}

    # Cleared first, so that wan.delta existing means one thing only: it is this
    # round's interface delta.  Every path below that cannot measure this round
    # returns with the file gone, and the series then falls back to the attributed
    # sample - without this, a device that disappeared mid-session would leave the
    # last delta on disk and the chart would keep drawing it every round.
    rm -f "$STATE_DIR/wan.delta"
    # Never span an attributed fallback interval with a later WAN delta.
    if ! wan_if; then rm -f "$STATE_DIR/wan.abs"; return 0; fi
    path="$base/$WAN_IF/ifindex"
    [ ! -r "$path" ] || read -r idx < "$path"
    raw=$(iface_stat "$WAN_IF")
    [ ! -r "$path" ] || read -r after < "$path"
    if [ -z "$raw" ] || [ "$idx" != "$after" ]; then
        WAN_IF=
        rm -f "$STATE_DIR/wan.abs"
        return 0
    fi
    read -r nd nu <<EOF
$raw
EOF
    # Invalid readings break continuity, never replace the cumulative total.
    case "$nd $nu $idx" in " "*|*"  "*|*[!0-9" "]*)
        WAN_IF=
        rm -f "$STATE_DIR/wan.abs"
        return 0 ;;
    esac

    pd=; pu=
    if [ -s "$STATE_DIR/wan.abs" ]; then
        { read -r pd; read -r pu; read -r prev || :; } < "$STATE_DIR/wan.abs"
    fi
    case "$pd" in ''|*[!0-9]*) pd= ;; esac
    case "$pu" in ''|*[!0-9]*) pu= ;; esac

    # The very first reading is a baseline and contributes nothing.  These
    # counters are the device's since it came up, which on a router that has been
    # running for a week is a week of traffic; counting that as the session's
    # first round would publish a total that never happened.
    if [ -z "$pd" ] || [ -z "$pu" ] ||
       { [ -n "$prev" ] && [ "$prev" != "$WAN_IF:$idx" ]; }; then
        cd=0; cu=0
    else
        # A reset in one direction must not replay the other counter.
        if [ "$nd" -lt "$pd" ]; then cd=$nd; else cd=$((nd - pd)); fi
        if [ "$nu" -lt "$pu" ]; then cu=$nu; else cu=$((nu - pu)); fi
    fi

    td=0; tu=0
    if [ -s "$STATE_DIR/wan.tsv" ]; then
        { read -r td; read -r tu; } < "$STATE_DIR/wan.tsv"
    fi
    case "$td" in ''|*[!0-9]*) td=0 ;; esac
    case "$tu" in ''|*[!0-9]*) tu=0 ;; esac

    printf '%s\n%s\n' "$((td + cd))" "$((tu + cu))" > "$STATE_DIR/wan.tsv.new" 2>/dev/null &&
        mv -f "$STATE_DIR/wan.tsv.new" "$STATE_DIR/wan.tsv"
    printf '%s\n%s\n' "$cd" "$cu" > "$STATE_DIR/wan.delta.new" 2>/dev/null &&
        mv -f "$STATE_DIR/wan.delta.new" "$STATE_DIR/wan.delta"
    printf '%s\n%s\n%s\n' "$nd" "$nu" "$WAN_IF:$idx" > "$STATE_DIR/wan.abs.new" 2>/dev/null &&
        mv -f "$STATE_DIR/wan.abs.new" "$STATE_DIR/wan.abs"
    return 0
}

# ---------------------------------------------------------------- attribution
classify() {
    local guard=
    CLIENT_LIMITED=0
    if [ "$CFG_VETO4" = all ] || [ "$CFG_VETO6" = all ] ||
       grep -Eq '"(unknown_bytes|unknown_baselines|closed_lost|closed_gap_events|invalid_rows|counter_resets)":[1-9]' "$STATE_DIR/conntrack.json" 2>/dev/null; then
        CLIENT_LIMITED=1
    fi
    if [ "${CT_CONTIGUOUS:-0}" != 1 ]; then
        # A failed scan cannot establish an idle interval.
        rm -f "$STATE_DIR/sample.tsv"
        return 0
    fi
    if [ -s "$STATE_DIR/acct.ct-overlap" ]; then
        guard="$STATE_DIR/acct.ct-overlap"
        if [ "$ACCT_ON" = 1 ] || [ ! -s "$STATE_DIR/flow.delta" ]; then
            rm -f "$guard"
            guard=
        fi
    fi
    if [ ! -s "$STATE_DIR/flow.delta" ]; then
        if [ -n "$WINDOW_FILE" ]; then
            printf '#totals\t0\t0\n' > "$WINDOW_FILE" || return 1
        fi
        # No traffic this round is a fact worth recording: the series keeps a
        # point for it, so a quiet spell reads as zero rather than as a gap.
        printf '0\n0\n' > "$STATE_DIR/sample.new" && mv -f "$STATE_DIR/sample.new" "$STATE_DIR/sample.tsv"
        return 0
    fi
    # One claim for all views of the same committed scan. Do not compare
    # byte counts or timestamps: identical successive deltas are valid.
    ln "$STATE_DIR/flow.delta" "$STATE_DIR/flow.applied" 2>/dev/null || return 1
    rm -f "$STATE_DIR/pins.new" "$STATE_DIR/ac.new"
    awk -v rules="$STATE_DIR/cx0.tsv" -v dns="${ROUND_HINTS:-$STATE_DIR/dnsmap.tsv}" -v tot="$STATE_DIR/totals.tsv" \
        -v pins="$STATE_DIR/pins.tsv" -v nextpins="$STATE_DIR/pins.new" -v epoch="$STATE_DIR/epoch" \
        -v sourcefile="$STATE_DIR/flow.sources" -v tick="${CT_SOURCE_TICK:-}" \
        -v active="$STATE_DIR/flow.state" -v detail="${WINDOW_FILE:-}" \
        -v cli="$STATE_DIR/clients.tsv" -v rt="$STATE_DIR/router.tsv" -v st="$STATE_DIR/stat.tsv" \
        -v acfile="$STATE_DIR/ac.tsv" -v acnew="$STATE_DIR/ac.new" \
        -v nmap="${ROUND_LABELS:-$STATE_DIR/namemap.tsv}" -v smp="$STATE_DIR/sample.new" \
        -v lan4="$CFG_LAN4" -v veto4="$CFG_VETO4" -v lan6="$CFG_LAN6" -v veto6="$CFG_VETO6" -v self="$CFG_SELF" -v acct="$ACCT_ON" -v guard="$guard" "$LAN6_AWK"'
    '"$DNSKEY_AWK"'
    # A shared address is not evidence for whichever site resolved last.
    # Retain aliases only when their displayed kind and label agree.
    function labelof(host) {
        return (host in nm) ? nm[host] : "site\t" app_of(host)
    }
    function remember(key,host,   old) {
        if (key in hints && hints[key]!=host) ambiguous[key]=1
        if (!(key in hints)) hints[key]=host
        else {
            old=hints[key]
            if (old!="" && old!=host && labelof(old)!=labelof(host)) hints[key]=""
        }
    }
    # The registrable domain: what to show when a host name was in neither
    # catalogue, i.e. an unidentified website.  A small public-suffix list is
    # enough here.
    '"$SITE_AWK"'
    # Last resort: what the protocol and port alone say.  This is the layer that
    # turns an unnamed encrypted flow into "SSL/TLS" (or QUIC / HTTP / ...)
    # rather than leaving it in an undifferentiated heap.
    #
    # Everything here is decidable from the 5-tuple, which is the honest limit
    # of this design: a gateway that inspects payloads can also name media
    # containers (FLV, MP4) and obscure protocols, and that is out of reach
    # without deep packet inspection.
    function proto_bucket(proto, port,   p) {
        p = port + 0
        if (proto == "icmp" || proto == "icmpv6" || proto == "ipv6-icmp") return "ICMP"
        if (proto == "udp" && p == 443) return "QUIC"
        if (proto == "tcp" && (p == 443 || p == 8443 || p == 9443)) return "SSL/TLS"
        if (proto == "tcp" && (p == 80 || p == 8080 || p == 8000 || p == 8880)) return "HTTP"
        if (p == 53 || p == 853 || p == 5353 || p == 5355) return "DNS"
        if (proto == "udp" && (p == 3478 || p == 3479 || p == 3480 || p == 19302 || p == 5349)) return "STUN"
        if (proto == "tcp" && (p == 554 || p == 8554)) return "RTSP"
        if (proto == "tcp" && p == 1935) return "RTMP"
        if (p == 25 || p == 110 || p == 143 || p == 465 || p == 587 || p == 993 || p == 995) return "Email"
        if (p == 22 || p == 2222) return "SSH"
        if (p == 23) return "Telnet"
        if (p == 20 || p == 21) return "FTP"
        if (p == 3389) return "RDP"
        if (p == 139 || p == 445) return "SMB"
        if (p == 1883 || p == 8883) return "MQTT"
        if (p == 1812 || p == 1813 || p == 1645 || p == 1646) return "RADIUS"
        if (p == 5060 || p == 5061) return "SIP"
        if (p == 1701) return "L2TP"
        if (p == 1723) return "PPTP"
        if (p == 500 || p == 4500) return "IPSec"
        if (p == 1433) return "MSSQL"
        if (p == 3306) return "MySQL"
        if (p == 5432) return "PostgreSQL"
        if (p == 6379) return "Redis"
        if (p == 123) return "NTP"
        if (p == 161 || p == 162) return "SNMP"
        if (p == 67 || p == 68) return "DHCP"
        return "Other"
    }
    BEGIN {
        if (guard != "") {
            while ((getline l < guard) > 0) {
                split(l, f, "\t")
                client=dnskey(tolower(f[1]))
                if (f[2]+0) skipdown[client]=1
                if (f[3]+0) skipup[client]=1
            }
            close(guard)
        }
        # the router own LAN addresses: a flow sourced by one of them is the
        # box talking (mostly the outbound connections of a local proxy), not a
        # client, so it belongs with the tunnel rather than in the client list
        nself = split(self, slf, " ")
        for (i = 1; i <= nself; i++) if (slf[i] != "") isself[slf[i]] = 1
        # namemap.tsv, not the catalogues: resolve_names() has already turned
        # every host name we have seen into app|cat|site plus a display name,
        # so this file stays small and the poll stays cheap.
        while ((getline l < nmap) > 0) {
            split(l, f, "\t")
            if (f[1] != "" && f[3] != "") nm[f[1]] = f[2] "\t" f[3]
        }
        close(nmap)
        # Preserve a confirmed name on the same kernel connection lifetime.
        # Import only pins from this mode, and discard inactive lifetimes.
        if ((getline generation < epoch) > 0 && generation!="") {
            if ((getline l < pins)>0 && l==generation) {
                while ((getline l < pins)>0) {
                    split(l,f,"\t"); pinned[f[1]]=f[2]; strong[f[1]]=f[3]; have_pins=1
                }
                close(pins)
            }
        }
        close(epoch)
        while ((getline l < dns) > 0) {
            fields=split(l,f,"\t")
            if ((fields!=5 && fields!=6) || f[2]=="") continue
            client=f[1]; dest=f[3]
            if (length(client)!=39 && index(client,":")) client=dnskey(client)
            if (length(dest)!=39 && index(dest,":")) dest=dnskey(dest)
            if (client=="" || dest=="") continue
            pair=client "|" dest
            if (f[4]+0) {
                pair=pair "|tcp|" f[4] "|" f[5]
                pair=pair "|" (fields==6 ? f[6] : "legacy")
            } else if (fields==6 && f[6]=="dual") {
                # Cross-family hints expire with their two-address proof.
                indirect[pair]=1
            }
            remember(pair,f[2])
        }
        close(dns)
        while ((getline l < rules) > 0) {
            if (split(l,f,"\t")==2) assisted[f[1]]=f[2]
        }
        close(rules)
        while ((getline l < tot) > 0) { split(l, f, "\t"); up[f[1]] = f[2] + 0; dn[f[1]] = f[3] + 0 }
        close(tot)
        if (!acct) {
            while ((getline l < cli) > 0) { split(l, f, "\t"); cb[f[1]] = f[2] + 0; cdown[f[1]]=f[3]+0; cup[f[1]]=f[4]+0 }
            close(cli)
        }
        if ((getline l < rt) > 0) rb_total = l + 0        # router.tsv is a single running total
        close(rt)
        if ((getline l < st) > 0) { split(l, f, "\t"); m_c = f[1] + 0; m_g = f[2] + 0; k_b = f[3] + 0; k_o = f[4] + 0 }
        close(st)
        # per (application, client) totals, so the page can show which device
        # drove an application and how many devices used it.
        # NOTE: no apostrophes in comments inside an awk program - one would
        # close the single-quoted program the shell is already inside.
        while ((getline l < acfile) > 0) {
            split(l, f, "\t")
            if (f[1] != "" && f[2] != "") ac[f[1] "|" f[2]] = f[3] + 0
        }
        close(acfile)
    }
    {
        # Read in lockstep including non-client rows. A stale, absent or
        # malformed companion can only reduce proof, never change CT bytes.
        proven=0
        if (tick>0 && !exhausted) {
            if ((getline rec < sourcefile)<=0) exhausted=1
            else if (split(rec,credit,"\t")==8 && credit[1]==tick && credit[2]==$1 &&
                     credit[3]==$2 && credit[4]==$3 && credit[3]<9007199254740992 && credit[4]<9007199254740992 &&
                     credit[5]~/^[0-9]+$/ && credit[6]~/^[0-9]+$/ && credit[7]~/^[0-9]+$/ && credit[8]~/^[0-9]+$/ &&
                     credit[5]+credit[7]<=$2+0 && credit[6]+credit[8]<=$3+0) proven=1
        }
        split($1, k, "|")                 # family|proto|src|sport|dst|dport
        proto = k[2]; src = k[3]; dst = k[5]; port = k[6]
        u = $2 + 0; d = $3 + 0; t = u + d
        if (t <= 0) next
        outbound=1
        # Unknown ownership is already separated in the CT scan. A
        # legacy delta without a verified local source must not bill router.
        if (!lan(src) || (src in isself)) {
            if (!(dst in isself) && lan(dst)) {
                outbound=0; peer=src; src=dst; dst=peer; port=k[4]
                v=u; u=d; d=v
            } else {
                if (src in isself) rb["local"] += t
                next
            }
        }
        # Never offset CT bytes with nft bytes measured at another layer.
        # Only the client ledger can overlap. Applications remain CT-only.
        if (!acct) {
            cu=u; cd=d
            if (guard != "") {
                client=dnskey(tolower(src))
                if (client in skipup) cu=0
                if (client in skipdown) cd=0
            }
            cb[src] += cu+cd; cdown[src] += cd; cup[src] += cu
        }

        dom=""; kind="transport"; site=""; evidence="transport"
        if (outbound && k[7]=="z:0") {
            pair=dnskey(src) "|" dnskey(dst)
            flow=pair "|" proto "|" k[4] "|" port
            flow=flow "|" (k[8]!="" ? k[8] : "legacy")
            if (flow in hints) {
                dom=ambiguous[flow] ? "-" : hints[flow]
                if (strong[$1] && ($1 in pinned) && pinned[$1]!=dom) dom="-"
                strong[$1]=1
            } else if ($1 in pinned) dom=pinned[$1]
            else if (pair in hints) dom=hints[pair]
            if (!strong[$1] && (pair in hints) && hints[pair]!=dom) dom="-"
            if (generation!="" && k[8] ~ /^id:[0-9]+$/ && dom!="" &&
                (strong[$1] || !(pair in indirect) || dom=="-")) {
                pinned[$1]=dom; have_pins=1
            }
            if (dom=="-") dom=""
            if (dom!="") {
                # A catalogue label can agree across aliases without proving
                # which website the client visited. Never pick the first alias.
                if (strong[$1]) {
                    evidence="flow_hint"
                    if (!ambiguous[flow]) site=dom
                } else if (pair in hints && hints[pair]==dom && !ambiguous[pair]) {
                    evidence="client_dns"; site=dom
                } else evidence="label_only"
            }
        }

        # The three kinds below must partition the client traffic, so the
        # counters are bumped only once the kind is known.
        if (dom == "") {
            # No reliable name. Use only the verified protocol bucket.
            a = outbound && ($1 in assisted) ? assisted[$1] : proto_bucket(proto, port)
            k_o += t
        }
        else {
            # resolve_names() answered this host name already; the fallback only
            # covers the first poll of a brand new name.
            if (dom in nm) { split(nm[dom], np, "\t"); kind = np[1]; a = np[2] }
            else           { kind = "site"; a = app_of(dom) }

            if (kind == "cat") k_b += t
            else m_c += t
        }
        up[a] += u; dn[a] += d
        ac[a "|" src] += t
        # The local window is another view of this delta, not a second ledger.
        # Exclude router services and intra-LAN traffic from the gateway view.
        if (detail!="" && !(dst in isself) && !lan(dst)) {
            wk=src "\t" proto "\t" kind "\t" a "\t" site "\t" evidence
            if (!(wk in wu) && ++groups>2048) wk="-\t-\toverflow\t-\t\toverflow"
            window_up+=u; window_down+=d
            wu[wk]+=u; wd[wk]+=d
            if (proven) {
                swu[wk]+=credit[outbound?5:6]; swd[wk]+=credit[outbound?6:5]
                ppu[wk]+=credit[outbound?7:8]; ppd[wk]+=credit[outbound?8:7]
            }
        }
        # client-side throughput of this round, for the two-tier series; the
        # proxy tunnel is excluded because what it carries is already counted
        # on the client side of the flow
        sd += d; su += u
    }
    END {
        if (generation!="") {
            print generation > nextpins
            while (have_pins && (getline l < active)>0) {
                # @closed alone can contain 2048 retired identities.
                if (substr(l,1,1)=="@") continue
                sep=index(l,"\t")
                if (!sep) continue
                id=substr(l,1,sep-1)
                if (id in pinned) print id "\t" pinned[id] "\t" (strong[id]+0) > nextpins
            }
            close(active)
            close(nextpins)
        }
        for (x in up) { if (up[x] + dn[x] > 0) printf "%s\t%.0f\t%.0f\n", x, up[x], dn[x] > tot }
        # Only one source contributes to clients.tsv in each round.
        if (!acct) for (y in cb) {
            if (cb[y] > 0) printf "%s\t%.0f\t%.0f\t%.0f\n", y, cb[y], cdown[y], cup[y] > cli
        }
        printf "%.0f\n", rb_total + rb["local"] > rt
        printf "%.0f\t%.0f\t%.0f\t%.0f\n", m_c, m_g, k_b, k_o > st
        printf "%.0f\n%.0f\n", sd, su > smp
        for (wk in wu) {
            extra=(wk in swu)?sprintf("\t%.0f\t%.0f\t%.0f\t%.0f",swu[wk],swd[wk],ppu[wk],ppd[wk]):""
            printf "%s\t%.0f\t%.0f%s\n", wk,wu[wk],wd[wk],extra > detail
        }
        if (detail!="") printf "#totals\t%.0f\t%.0f\n", window_up,window_down > detail
        for (z in ac) {
            if (ac[z] <= 0) continue
            split(z, zp, "|")
            printf "%s\t%s\t%.0f\n", zp[1], zp[2], ac[z] > acnew
        }
    }' "$STATE_DIR/flow.applied" || return 1
    if [ -n "$guard" ]; then
        rm -f "$guard"
        CLIENT_LIMITED=1
        log "client accounting: excluded directions already billed during conntrack gap"
    fi
    [ -f "$STATE_DIR/pins.new" ] && mv -f "$STATE_DIR/pins.new" "$STATE_DIR/pins.tsv"
    [ -f "$STATE_DIR/ac.new" ] && mv -f "$STATE_DIR/ac.new" "$STATE_DIR/ac.tsv"
    [ -f "$STATE_DIR/sample.new" ] && mv -f "$STATE_DIR/sample.new" "$STATE_DIR/sample.tsv"
    return 0
}

# ------------------------------------------------------------ 1 s peak tracker
# The peak statistic on the page has to be a peak the data can actually support.
# The series the chart draws holds one average per round, so the highest thing in
# it is the highest round average: a 991 Mbps speed test that lasted about a
# second divided by a ten second round reads 12.9 MiB/s, and the note beside the
# curve called that the peak.  The one second samples are taken here anyway, so
# the maximum of them is kept and published separately.

# Parse the sample the tick loop just asked for.  This runs once a second, so it
# is pure shell: a sed or an awk here would be another process charged to every
# tick, which is the cost the meter was already fixed for once.
# Use the same boot clock as live.sh and rpcd. During a partial package
# replacement, fall back to one-second sleeps and skip unverifiable peaks.
peak_clock() {
    if ! command -v live_clock >/dev/null 2>&1; then
        [ -r "$SELF_DIR/live-watch.sh" ] || return 1
        . "$SELF_DIR/live-watch.sh"
    fi
    live_clock
}

peak_read() {
    local lj d u token
    # Tested before the read, not left to the redirect: a failed redirection is
    # reported by the shell itself, so the 2>/dev/null on the read does not
    # silence it, and this runs every second - a router that logged a missing
    # file once a tick would write 86400 lines a day about nothing.
    [ -r "$STATE_DIR/live.json" ] || return 0
    # The timestamp, ready flag and rates precede the five-minute chart.
    # Stop after the header on BusyBox ash. Fall back on shells without -n.
    IFS= read -r -n 192 lj 2>/dev/null < "$STATE_DIR/live.json" ||
        IFS= read -r lj 2>/dev/null < "$STATE_DIR/live.json" || return 0
    case "$lj" in
        *'"ready":1'*) ;;
        *) return 0 ;;
    esac
    case "$lj" in
        *'"monotonic_ms":'*) token=${lj#*'"monotonic_ms":'}; token=${token%%,*} ;;
        *) return 0 ;;
    esac
    case "$token" in ''|*[!0-9]*|0[0-9]*) return 0 ;; esac
    [ "${#token}" -le 15 ] && peak_clock &&
        [ "$live_ms" -ge "$token" ] && [ $((live_ms - token)) -lt 5000 ] &&
        [ "$token" -gt "${PEAK_LAST_SAMPLE:--1}" ] || return 0
    d=${lj#*'"bps_down":'}; d=${d%%[!0-9]*}
    u=${lj#*'"bps_up":'};   u=${u%%[!0-9]*}
    case "$d" in ''|*[!0-9]*) return 0 ;; esac
    case "$u" in ''|*[!0-9]*) return 0 ;; esac
    [ "${#d}" -le 15 ] && [ "${#u}" -le 15 ] || return 0
    PEAK_LAST_SAMPLE=$token
    [ "$d" -gt "${PEAK_D:-0}" ] && PEAK_D=$d
    [ "$u" -gt "${PEAK_U:-0}" ] && PEAK_U=$u
    PEAK_N=$(( ${PEAK_N:-0} + 1 ))
    return 0
}

# Fold this round's maximum into the minute bucket the chart reads.  A maximum
# aggregates losslessly across tiers, which is why the peak is carried beside the
# series rather than inside its three files: summing tiers is where a silent
# arithmetic bug would hide, taking a maximum cannot be got wrong.
record_peak() {
    local b d u n file base last keep="${PEAK_MAX:-10080}"
    [ "${PEAK_N:-0}" -gt 0 ] || return 0
    b=$(( ${PEAK_AT:-$(date +%s 2>/dev/null || echo 0)} / 60 * 60 ))
    case "$b" in ''|*[!0-9]*) return 0 ;; esac
    file="$STATE_DIR/peaks.tsv"
    base="$STATE_DIR/peaks.base"
    d=$PEAK_D; u=$PEAK_U; n=$PEAK_N
    PEAK_D=0; PEAK_U=0; PEAK_N=0
    # The collector lock guarantees a single writer. Only the open minute
    # changes between ticks. Keep the sealed prefix in tmpfs and still
    # publish one complete file for concurrent readers.
    if [ "${PEAK_FILE:-}" != "$file" ] || [ ! -s "$file" ] || [ ! -f "$base" ] ||
       [ "${PEAK_KEEP:-}" != "$keep" ]; then
        PEAK_FILE=
        [ -f "$file" ] || : > "$file"
        # A reload may resume in the same minute. Recover its last row once.
        last=$(awk -F'\t' -v b="$b" -v out="$base" -v keep="$keep" '
            { row[NR % (keep+1)]=$0 }
            END {
                end=NR
                if (NR && split(row[NR % (keep+1)],f,"\t") && f[1]+0==b) {
                    end--
                    # Older AWK versions can emit an existing peak in
                    # scientific notation when merging a smaller sample.
                    for(i=2;i<=4;i++)
                        if(f[i]!~/^[0-9]+([.][0-9]+)?([eE][+-]?[0-9]+)?$/ || f[i]+0>=1e15) f[i]=0
                    printf "%.0f %.0f %.0f\n", f[2], f[3], f[4]
                } else print "0 0 0"
                printf "%s","" > out
                for(i=(end>=keep ? end-keep+1 : 1);i<=end;i++) print row[i % (keep+1)] > out
                if(close(out)!=0)exit 1
            }' "$file") || return 0
        read -r PEAK_DOWN PEAK_UP PEAK_COUNT <<EOF
$last
EOF
        PEAK_BUCKET=$b
    fi
    if [ "${PEAK_BUCKET:-}" = "$b" ]; then
        [ "$PEAK_DOWN" -le "$d" ] || d=$PEAK_DOWN
        [ "$PEAK_UP" -le "$u" ] || u=$PEAK_UP
        n=$((n + PEAK_COUNT))
    else
        PEAK_FILE=
        tail -n "$keep" "$file" > "$base" || return 0
    fi
    if { cat "$base" && printf '%s\t%s\t%s\t%s\n' "$b" "$d" "$u" "$n"; } > "$STATE_DIR/peaks.new" &&
       mv -f "$STATE_DIR/peaks.new" "$file"; then
        PEAK_FILE=$file; PEAK_KEEP=$keep; PEAK_BUCKET=$b
        PEAK_DOWN=$d; PEAK_UP=$u; PEAK_COUNT=$n
    fi
    return 0
}

# ---------------------------------------------------------------- throughput series
# One point per poll, in two tiers:
#
#   series10.tsv   10 s (or whatever interval is) for the last hour - sharp
#   series60.tsv   1 minute for the last day, and it persists in <datadir> so
#                  the day's context survives a reboot
#
# A point is <epoch> <TAB> <down bytes> <TAB> <up bytes> in that round.  The
# minute tier is the sum of the 10 s points inside it, flushed when the minute
# rolls over.
record_sample() {
    local ts="${1:-}" d u m cur_m cd cu n
    [ -n "$ts" ] || ts=$(date +%s 2>/dev/null || echo 0)
    # The point this series keeps is what the box actually carried, so it comes
    # from the interface counters.  The attribution cannot supply it: it is a
    # subset of the traffic, and a small one while the firewall offloads, which is
    # what made a gigabit transfer draw as a flat line.  The attributed sample is
    # kept as the fallback for the case where no WAN device could be identified,
    # where it is still better than publishing a series of zeroes.
    d=; u=
    if [ -s "$STATE_DIR/wan.delta" ]; then
        { read -r d; read -r u; } < "$STATE_DIR/wan.delta"
    fi
    case "$d" in ''|*[!0-9]*) d= ;; esac
    case "$u" in ''|*[!0-9]*) u= ;; esac
    if [ -z "$d" ] || [ -z "$u" ]; then
        [ "${CT_CONTIGUOUS:-0}" = 1 ] || return 0
        d=0; u=0
        if [ -s "$STATE_DIR/sample.tsv" ]; then
            { read -r d; read -r u; } < "$STATE_DIR/sample.tsv"
        fi
        case "$d" in ''|*[!0-9]*) d=0 ;; esac
        case "$u" in ''|*[!0-9]*) u=0 ;; esac
    fi

    printf '%s\t%s\t%s\n' "$ts" "$d" "$u" >> "$STATE_DIR/series10.tsv"
    # The ring only needs trimming once it can have overrun, and counting the
    # lines costs a process: check every 60th sample instead of every sample.
    SAMPLE_N=$(( ${SAMPLE_N:-0} + 1 ))
    if [ $((SAMPLE_N % 60)) -eq 0 ]; then
        n=$(wc -l < "$STATE_DIR/series10.tsv" 2>/dev/null || echo 0)
        if [ "$n" -gt "$SERIES10_MAX" ]; then
            tail -n "$SERIES10_MAX" "$STATE_DIR/series10.tsv" > "$STATE_DIR/series10.new" 2>/dev/null \
                && mv -f "$STATE_DIR/series10.new" "$STATE_DIR/series10.tsv"
        fi
    fi

    m=$((ts / 60 * 60))
    cur_m=0; cd=0; cu=0
    if [ -s "$STATE_DIR/minute.tsv" ]; then
        { read -r cur_m; read -r cd; read -r cu; } < "$STATE_DIR/minute.tsv"
    fi
    case "$cur_m" in ''|*[!0-9]*) cur_m=0 ;; esac
    case "$cd" in ''|*[!0-9]*) cd=0 ;; esac
    case "$cu" in ''|*[!0-9]*) cu=0 ;; esac

    if [ "$cur_m" -gt 0 ] && [ "$cur_m" != "$m" ]; then
        # The minute that just ended is complete.  It is written even when it
        # carried nothing: the chart distinguishes a quiet zero-rate minute
        # from a missing sample, which is drawn as a visible gap.
        #
        # Trimming and appending happen in one rewrite and one rename, so the
        # ring is never over its cap and never half-written: a collector killed
        # mid-round leaves either the old file or the new one, both of them
        # within the window.
        awk -F'\t' -v keep="$((SERIES60_MAX - 1))" -v p="$cur_m" -v d="$cd" -v u="$cu" '
            { line[NR] = $0 }
            END {
                start = NR - keep + 1
                if (start < 1) start = 1
                for (i = start; i <= NR; i++) print line[i]
                printf "%s\t%s\t%s\n", p, d, u
            }' "$CFG_DATADIR/series60.tsv" > "$CFG_DATADIR/.series60.new" 2>/dev/null \
            && mv -f "$CFG_DATADIR/.series60.new" "$CFG_DATADIR/series60.tsv"
        cd=0; cu=0; cur_m=$m
    fi
    [ "$cur_m" -gt 0 ] || cur_m=$m
    printf '%s\n%s\n%s\n' "$cur_m" "$((cd + d))" "$((cu + u))" > "$STATE_DIR/minute.tsv"
    return 0
}

# ------------------------------------------------------------- hour in progress
# Publish the part of the current hour the archive does not have yet: the
# difference between the live counters and the snapshot the last roll took.
# The archive only gets its first row when the clock crosses the hour, so a
# range view - which reads the archive - had nothing to show for the first hour
# after an install or a reflash, while the collector was measuring perfectly
# well.  This is the same difference roll_hour archives, so nothing is counted
# twice: what is already in the archive is subtracted out.  It lives in /tmp and
# never touches the overlay, because it is written every round.
# Collapse dual-stack addresses only with an unambiguous current MAC.
# Never merge by hostname, and do not alter the address-keyed byte ledger.
DEVICE_AWK='
    function valid_mac(hw) {
        return length(hw)==17 && hw!="00:00:00:00:00:00" &&
            hw ~ /^[0-9a-f][02468ace](:[0-9a-f][0-9a-f])+$/
    }
'
app_clients() {
    # The current-hour and session leaders share the same address/MAC lookup,
    # but only the hourly ranking subtracts the archived baseline.
    [ -z "${2:-}" ] || printf '' > "$2" || return 1
    awk -F'\t' -v prev="$1" -v devices="$STATE_DIR/devices.tsv" -v session="${2:-}" "$DEVICE_AWK"'
        BEGIN {
            while ((getline l < prev)>0) { split(l,f,"\t"); base[f[1],f[2]]=f[3]; have_base=1 }
            close(prev)
            while ((getline l < devices)>0)
                if (split(l,f,"\t")==4 && f[1]!="" && valid_mac(f[2])) mac[f[1]]=f[2]
            close(devices)
        }
        {
            d=have_base ? $3-base[$1,$2] : $3+0
            if (d<=0 && (session=="" || $3+0<=0)) next
            key=$1 SUBSEP (($2 in mac)?mac[$2]:$2)
            if (session!="" && have_base && $3+0>0) {
                if (!(key in all_bytes)) all_count[$1]++
                all_bytes[key]+=$3
                if ($3+0>all_peak[key]) { all_peak[key]=$3+0; all_ip[key]=$2 }
                if (all_bytes[key]>all_best[$1]) { all_best[$1]=all_bytes[key]; all_who[$1]=key }
            }
            if (d<=0) next
            if (!(key in bytes)) count[$1]++
            bytes[key]+=d
            if (d>peak[key]) { peak[key]=d; ip[key]=$2 }
            if (bytes[key]>best[$1]) { best[$1]=bytes[key]; who[$1]=key }
        }
        END {
            for (app in count) {
                printf "%s\t%.0f\t%.0f\t%s\n",app,count[app],best[app],ip[who[app]]
                if (session!="" && !have_base) {
                    printf "%s\t%.0f\t%.0f\t%s\n",app,count[app],best[app],ip[who[app]] > session
                    wrote=1
                }
            }
            for (app in all_count) {
                printf "%s\t%.0f\t%.0f\t%s\n",app,all_count[app],all_best[app],all_ip[all_who[app]] > session
                wrote=1
            }
            if (wrote && close(session)!=0) exit 1
        }' "$STATE_DIR/ac.tsv" 2>/dev/null
}

# An RPC may read several files across a rollover. Keep the same
# revision only while the archive and the live rows form one snapshot.
history_write() {
    local seq=0
    if [ -f "$STATE_DIR/cur.seq" ]; then
        read -r seq < "$STATE_DIR/cur.seq" || return 1
        case "$seq" in ''|*[!0-9]*) return 1 ;; esac
    fi
    printf '%s\n' "$((seq + 1))" > "$STATE_DIR/cur.seq.new" || return 1
    "$@" || return 1
    mv -f "$STATE_DIR/cur.seq.new" "$STATE_DIR/cur.seq"
}

publish_current() {
    [ ! -d "$STATE_DIR/arch/pending" ] || return 1
    history_write write_current "$@"
}

# Both callers declare hr, shr, swd and swu locally. Read the WAN pair
# through one descriptor and keep missing baselines at zero.
read_hour_counters() {
    hr=; shr=; swd=; swu=
    [ ! -r "$STATE_DIR/router.tsv" ] || IFS= read -r hr < "$STATE_DIR/router.tsv" || :
    [ ! -r "$1/router" ] || IFS= read -r shr < "$1/router" || :
    if [ -r "$1/wan.snap" ]; then
        { IFS= read -r swd || :; IFS= read -r swu || :; } < "$1/wan.snap" || :
    fi
    summary_uint "$hr" || hr=0
    summary_uint "$shr" || shr=0
    summary_uint "$swd" || swd=0
    summary_uint "$swu" || swu=0
}

write_current() {
    local arch="$STATE_DIR/arch" hour hr shr wd wu swd swu dwd dwu
    hour=${1:-}
    [ -n "$hour" ] || return 1
    mkdir -p "$arch" 2>/dev/null

    # Compare each client against the prior hour before selecting the leader.
    app_clients "$arch/ac.tsv" "${2:-}" > "$STATE_DIR/hour.agg" || return 1
    awk -F'\t' -v snap="$arch/totals.tsv" -v agg="$STATE_DIR/hour.agg" '
        BEGIN {
            while ((getline l < snap) > 0) {
                split(l, f, "\t"); su[f[1]] = f[2] + 0; sd[f[1]] = f[3] + 0
            }
            close(snap)
            while ((getline l < agg) > 0) {
                split(l, f, "\t")
                if (f[1] != "") { ac[f[1]] = f[2] + 0; ab[f[1]] = f[3] + 0; aw[f[1]] = f[4] }
            }
            close(agg)
        }
        {
            u = $2 - su[$1]; d = $3 - sd[$1]
            if (u < 0) u = 0
            if (d < 0) d = 0
            if (u + d > 0) {
                if (aw[$1] != "") printf "%s\t%.0f\t%.0f\t%s\t%.0f\t%.0f\n", $1, d, u, aw[$1], ab[$1], ac[$1]
                else printf "%s\t%.0f\t%.0f\n", $1, d, u
            }
        }' "$STATE_DIR/totals.tsv" > "$STATE_DIR/cur.apps.new" 2>/dev/null \
        && mv -f "$STATE_DIR/cur.apps.new" "$STATE_DIR/cur.apps" || return 1

    # Current and archived ranges use the same cumulative client ledger.
    awk -F'\t' -v snap="$arch/clients.tsv" '
        BEGIN {
            while ((getline l < snap) > 0) {
                split(l, f, "\t"); prev[f[1]]=f[2]+0
            }
            close(snap)
        }
        $2 > prev[$1] { printf "%s\t%.0f\n", $1, $2-prev[$1] }
    ' "$STATE_DIR/clients.tsv" > "$STATE_DIR/cur.clients.new" 2>/dev/null \
        && mv -f "$STATE_DIR/cur.clients.new" "$STATE_DIR/cur.clients" || return 1

    # the traffic the box itself carried, a single running number
    read_hour_counters "$arch"
    [ "$hr" -ge "$shr" ] || shr=0
    printf '%s\n' "$((hr - shr))" > "$STATE_DIR/cur.router.new" 2>/dev/null \
        && mv -f "$STATE_DIR/cur.router.new" "$STATE_DIR/cur.router" || return 1

    # The hour in progress in the device counters, differenced against the same
    # snapshot roll_hour advances: this is what lets a range view total up the
    # current hour from the interface rather than from the attribution.  The
    # session cumulative count must not be used here - inside a range it would
    # both repeat the part the archive already holds and mix a session reading
    # into an hour of it.
    #
    # Written only when the counters were actually measured, and removed when
    # they were not: the absence of the file is what tells the backend to leave
    # the field off the bucket, and the page to fall back to the attributed
    # numbers rather than show a range as carrying nothing.
    if [ -n "$WAN_IF" ] && [ -s "$STATE_DIR/wan.tsv" ]; then
        { read -r wd; read -r wu; } < "$STATE_DIR/wan.tsv"
        case "$wd" in ''|*[!0-9]*) wd=0 ;; esac
        case "$wu" in ''|*[!0-9]*) wu=0 ;; esac
        dwd=$((wd - swd)); [ "$dwd" -ge 0 ] || dwd=0
        dwu=$((wu - swu)); [ "$dwu" -ge 0 ] || dwu=0
        printf '%s\n%s\n' "$dwd" "$dwu" > "$STATE_DIR/cur.iface.new" 2>/dev/null \
            && mv -f "$STATE_DIR/cur.iface.new" "$STATE_DIR/cur.iface" || return 1
    else
        rm -f "$STATE_DIR/cur.iface" || return 1
    fi

    printf '%s\n' "$hour" > "$STATE_DIR/cur.hour.new" 2>/dev/null \
        && mv -f "$STATE_DIR/cur.hour.new" "$STATE_DIR/cur.hour" || return 1
    return 0
}

# ---------------------------------------------------------------- hour rollover
# Close the hour: append what the last hour carried to the persistent history.
#
# The live counters are deliberately NOT reset here.  They are the session the
# page shows, and zeroing them is what made the table appear to lose traffic on
# its own: the page reads the live totals, so at the top of every hour they fell
# back to whatever had arrived since that moment.  The history still has to hold
# one hour of bytes per row, so instead of resetting, this takes the difference
# between the live counters and a snapshot written at the previous roll.  Each
# hour records only its own traffic and the session total keeps growing, which is
# what the page implies it does.
#
# The snapshot lives in $STATE_DIR/arch and is only ever compared against, never
# shown.  A counter that went backwards - the rules were rebuilt, or the state
# directory was reset while the snapshot stayed on disk - is clamped to zero
# rather than archived as a negative or a wrapped number.
finish_hour() {
    python3 -BS "$SELF_DIR/hourly.py" "$STATE_DIR" "$CFG_DATADIR" "$1" "$CFG_RETENTION" || return 1
    rm -rf "$STATE_DIR/arch/staging"
}

roll_hour() { history_write archive_hour "$@"; }

archive_hour() {
    local hour now hr shr dhr n arch="$STATE_DIR/arch" stage="$STATE_DIR/arch/staging"
    [ ! -d "$arch/pending" ] || { finish_hour recover || return 1; }
    hour=${1:-}
    now=${2:-}
    [ -n "$hour" ] && [ -n "$now" ] || return 1
    mkdir -p "$stage" || return 1
    local wd wu swd swu dwd dwu
    mkdir -p "$arch" 2>/dev/null

    # router.tsv is a single running total, so a plain subtraction is the delta.
    read_hour_counters "$arch"
    dhr=$((hr - shr))
    [ "$dhr" -ge 0 ] || dhr=0

    # The interface counters, differenced exactly the way the router total above
    # is, and for the same reason: wan.tsv is a running total for the session
    # while the archive keeps one hour per row.  This row is the only place a
    # range view can get a total that flow offloading did not shrink - the app
    # rows in this same file are the attribution, which on the router this exists
    # for recorded 6% of what the device carried.  The snapshot is a separate
    # file from the other archives because the counters it measures are separate.
    #
    # A missing snapshot means the session has never been archived, so the whole
    # of it belongs to this hour; a counter that went backwards - the state
    # directory was reset while the snapshot survived - is clamped instead of
    # being archived as a wrapped number.
    wd=0; wu=0
    if [ -s "$STATE_DIR/wan.tsv" ]; then
        { read -r wd; read -r wu; } < "$STATE_DIR/wan.tsv"
    fi
    case "$wd" in ''|*[!0-9]*) wd=0 ;; esac
    case "$wu" in ''|*[!0-9]*) wu=0 ;; esac
    dwd=$((wd - swd))
    [ "$dwd" -ge 0 ] || dwd=0
    dwu=$((wu - swu))
    [ "$dwu" -ge 0 ] || dwu=0

    # The applications, and the week-tier point, in one pass over the totals.
    #
    # totals.tsv is <name>\t<up>\t<down>, while hourly.tsv - and everything that
    # reads it - is <hour>\t<kind>\t<name>\t<down>\t<up>.  The two columns are
    # therefore written in the opposite order here on purpose: copying them
    # straight across swaps download and upload in the hourly view.
    #
    # The week view uses the same WAN delta as the archived interface.
    # Only fall back to attributed traffic when no interface was measured.
    # Stored as a point rather than aggregated from hourly.tsv on demand, because
    # that file keys hours by a timestamp string, and turning "2026-09-16T16"
    # back into an epoch needs a date parser the week view should not depend on.
    #
    # A row with no traffic this hour is left out rather than archived as a zero:
    # the hour is reconstructed by summing what is there, and a name that was
    # idle for an hour does not need a line saying so.
    : > "$arch/point" || return 1
    : > "$stage/hourly.tsv" || return 1
    awk -F'\t' -v h="$hour" -v snap="$arch/totals.tsv" -v rt="$dhr" \
        -v t="$now" -v pt="$arch/point" '
        BEGIN {
            while ((getline l < snap) > 0) {
                split(l, f, "\t")
                su[f[1]] = f[2] + 0; sd[f[1]] = f[3] + 0
            }
            close(snap)
        }
        {
            u = $2 - su[$1]; d = $3 - sd[$1]
            if (u < 0) u = 0
            if (d < 0) d = 0
            if (u + d <= 0) next
            printf "%s\tapp\t%s\t%.0f\t%.0f\n", h, $1, d, u
            td += d; tu += u
        }
        END { printf "%s\t%.0f\t%.0f\n", t, td + rt, tu > pt }
    ' "$STATE_DIR/totals.tsv" >> "$stage/hourly.tsv" || return 1
    if [ "$dwd" -gt 0 ] || [ "$dwu" -gt 0 ] ||
       { [ -n "${WAN_IF:-}" ] && [ -s "$STATE_DIR/wan.tsv" ]; }; then
        printf '%s\t%s\t%s\n' "$now" "$dwd" "$dwu" > "$stage/series1h.tsv" || return 1
    else
        cat "$arch/point" > "$stage/series1h.tsv" 2>/dev/null || return 1
    fi
    # clients.tsv covers both counter sources, including mid-hour switches.
    if [ -s "$STATE_DIR/clients.tsv" ]; then
        awk -F'\t' -v h="$hour" -v snap="$arch/clients.tsv" '
            BEGIN {
                while ((getline l < snap) > 0) { split(l, f, "\t"); sb[f[1]] = f[2] + 0 }
                close(snap)
            }
            {
                b = $2 - sb[$1]
                if (b < 0) b = 0
                if (b > 0) printf "%s\tclient\t%s\t%.0f\t0\n", h, $1, b
            }
        ' "$STATE_DIR/clients.tsv" >> "$stage/hourly.tsv" || return 1
    fi

    app_clients "$arch/ac.tsv" > "$arch/hour.agg" || return 1
    awk -F'\t' -v h="$hour" '
        $1 != "" && $4 != "" { printf "%s\tapptop\t%s\t%s\t%.0f\t%.0f\n", h, $1, $4, $3 + 0, $2 + 0 }
    ' "$arch/hour.agg" >> "$stage/hourly.tsv" || return 1

    if [ "$dhr" -gt 0 ]; then
        printf '%s\trouter\tproxy\t%s\t0\n' "$hour" "$dhr" >> "$stage/hourly.tsv" || return 1
    fi

    # The interface counters for this hour, as one more kind of row.  The name
    # column is a placeholder: this row is a total and not an application, so
    # every reader keys on the kind and keeps it out of the app and client
    # lists - a row named "-" in the application table is the failure mode this
    # avoids.  Written only when the hour carried something, which is exactly
    # how the router row above keeps a repeated roll of the same hour from
    # archiving the same bytes twice.
    if [ "$dwd" -gt 0 ] || [ "$dwu" -gt 0 ]; then
        printf '%s\twan\t-\t%s\t%s\n' "$hour" "$dwd" "$dwu" >> "$stage/hourly.tsv" || return 1
    fi

    printf '%s\n' "$hr" > "$stage/router" || return 1
    printf '%s\n%s\n' "$wd" "$wu" > "$stage/wan.snap" || return 1
    printf '%s\n' "$hour" > "$stage/hour" || return 1
    finish_hour prepare || return 1

    n=$(wc -l < "$CFG_DATADIR/series1h.tsv" 2>/dev/null || echo 0)
    if [ "$n" -gt "$SERIES1H_MAX" ]; then
        tail -n "$SERIES1H_MAX" "$CFG_DATADIR/series1h.tsv" > "$CFG_DATADIR/.series1h.new" 2>/dev/null \
            && mv -f "$CFG_DATADIR/.series1h.new" "$CFG_DATADIR/series1h.tsv"
    fi

    log "hourly bucket $hour written"
    return 0
}

# ---------------------------------------------------------------- snapshot for rpcd
# Most timestamps and option labels contain no JSON escape characters.
# Keep simple strings on the shell path and sanitize control characters
# before escaping quotes and backslashes in unusual labels.
json_escape() {
    local value="$1"
    case "$value" in
        *[[:cntrl:]]*) value=$(printf '%s' "$value" | LC_ALL=C tr '[:cntrl:]' ' ') ;;
    esac
    case "$value" in
        *\\*|*'"'*) printf '%s' "$value" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' ;;
        *) printf '%s' "$value" ;;
    esac
}

summary_self() {
    local input="$1" IFS=' ' n=0 addr
    # Ordinary address labels have no shell wildcard or JSON escape characters.
    # Normalize unusual configured input before writing a JSON string.
    case "$input" in
        *[!0123456789abcdefABCDEF:.\ ]*)
            printf '%s' "$input" | tr ' ' '\n' | grep -v '^$' | head -4 | LC_ALL=C tr '[:cntrl:]' ' ' | sed -e 's/ *$//' -e 's/\\/\\\\/g' -e 's/"/\\"/g'
            ;;
        *)
            # The character whitelist makes word splitting safe (no glob).
            for addr in $input; do
                [ "$n" -lt 4 ] || break
                [ "$n" -eq 0 ] || printf ' '
                printf '%s' "$addr"
                n=$((n + 1))
            done
            ;;
    esac
    return 0
}

# Unquoted JSON counters must be canonical. Reject oversized values before
# passing them to a numeric conversion or to the browser.
summary_uint() {
    case "$1" in ''|0?*|*[!0-9]*) return 1 ;; esac
    [ "${#1}" -le 20 ]
}

SUMMARY_AWK='
    function amount(v) { return length(v)<=20 && v ~ /^[0-9]+$/ }
    function label(s,    escaped) {
        if (s !~ /[[:cntrl:]"\\]/) return s
        gsub(/[[:cntrl:]]/, " ", s)
        while (match(s,/["\\]/)) {
            escaped=escaped substr(s,1,RSTART-1) "\\" substr(s,RSTART,1)
            s=substr(s,RSTART+1)
        }
        return escaped s
    }
'

# Only reuse the aggregation made by a successful publish in this call.
# Pending rollovers and failed writes must still get a fresh session summary.
publish_round() {
    local agg=
    if [ -n "$2" ] && publish_current "$2" "$STATE_DIR/ac.agg"; then
        agg="$STATE_DIR/ac.agg"
    fi
    write_summary "$1" "$2" "$agg"
}

write_summary() {
    local stamp hour flows dnsmap wd wu coverage pending rounds router
    local totals="$STATE_DIR/totals.tsv" acagg="${3:-}"
    [ -f "$totals" ] && [ -r "$totals" ] || totals=/dev/null
    if [ "$#" -eq 0 ]; then
        sample_clock
        stamp=$SAMPLE_AT; hour=$SAMPLE_HOUR
    else
        stamp=$1; hour=${2:-}
        summary_uint "$stamp" || stamp=0
    fi
    pending=; rounds=; router=
    [ ! -r "$STATE_DIR/pending" ] || IFS= read -r pending < "$STATE_DIR/pending" || :
    [ ! -r "$STATE_DIR/rounds" ] || IFS= read -r rounds < "$STATE_DIR/rounds" || :
    [ ! -r "$STATE_DIR/router.tsv" ] || IFS= read -r router < "$STATE_DIR/router.tsv" || :
    summary_uint "$pending" || pending=0
    summary_uint "$rounds" || rounds=0
    summary_uint "$router" || router=0
    # wc -l, not "grep -c . || echo 0": an empty file makes grep print 0 *and*
    # exit non-zero, so the fallback would append a second 0 and the "field":
    # value would end up spanning two lines, which is not valid JSON.
    flows=${ROUND_FLOW_LINES:-}
    summary_uint "$flows" || flows=$(wc -l < "$STATE_DIR/flow.state" 2>/dev/null) || flows=0
    summary_uint "$flows" || flows=0
    dnsmap=${ROUND_DNS_LINES:-}
    summary_uint "$dnsmap" || dnsmap=$(wc -l < "$STATE_DIR/dnsmap.tsv" 2>/dev/null) || dnsmap=0
    summary_uint "$dnsmap" || dnsmap=0

    coverage=observed
    if [ "$ACCT_ON" != 1 ] && [ "${CLIENT_CT_OK:-0}" != 1 ]; then
        coverage=unavailable
    elif [ "${CLIENT_LIMITED:-0}" = 1 ]; then
        coverage=limited
    fi

    {
        printf '{"collected_at":%s,"interval":%s,"hour":"' "$stamp" "$CFG_INTERVAL"
        json_escape "$hour"
        printf '","flows":%s,"dnsmap_lines":%s,' "$flows" "$dnsmap"
        # Collector metadata, at the top level of the snapshot because that is
        # where the page reads it from: which build is running, whether the
        # per-host counters are behind the client totals, how many host names are
        # still waiting, and which addresses count as the box itself.  These are
        # not totals and must not be nested inside "totals", or the page would
        # silently render none of them.
        printf '"version":"%s"' "$COLLECTOR_VERSION"
        printf ',"identification":"%s","evidence":%s' "$CFG_MODE" "$IDENTITY"
        printf ',"acct":%s' "$ACCT_ON"
        # Forcing the nft counters on a router that offloads is the one
        # combination that undercounts silently, so the page is told to say so
        # rather than leaving the reader to notice that the client traffic is
        # smaller than what the box itself carried.
        [ "$ACCT_ON" = "1" ] && [ "$ACCT_OFFLOAD" = "1" ] && printf ',"acct_offload":1'
        if [ "$ACCT_ON" = "1" ]; then
            printf ',"accounted":{'
            awk -F'\t' "$SUMMARY_AWK"'amount($2) && amount($3) { d += $2; u += $3 } END { printf "\"down\":%.0f,\"up\":%.0f}", d + 0, u + 0 }' \
                "$STATE_DIR/acct.tsv" 2>/dev/null || printf '"down":0,"up":0}'
        fi
        if [ -s "$STATE_DIR/acct.off" ]; then
            local acct_reason=
            IFS= read -r acct_reason < "$STATE_DIR/acct.off" 2>/dev/null || :
            printf ',"acct_error":"'
            json_escape "$acct_reason"
            printf '"'
        fi
        # The total the box actually carried, read from the WAN device's own
        # counters.  Published beside the attribution instead of folded into it,
        # because the two answer different questions: this is how much traffic
        # there was, while "totals" is how much of it the attribution could name.
        # Offloading does not touch it, which is what makes it the number to trust
        # on a router whose firewall forwards in the fast path.
        #
        # Written only when a WAN device was identified.  The absence of "iface"
        # is what tells the page to fall back to the attributed numbers rather
        # than show a total of zero.
        if [ -n "$WAN_IF" ] && [ -s "$STATE_DIR/wan.tsv" ]; then
            wd=0; wu=0
            { read -r wd; read -r wu; } < "$STATE_DIR/wan.tsv"
            summary_uint "$wd" || wd=0
            summary_uint "$wu" || wu=0
            printf ',"iface":{"dev":"'
            json_escape "$WAN_IF"
            printf '","down":%s,"up":%s}' "$wd" "$wu"
        fi
        # Whether the firewall offloads, always published: the attribution is
        # partial when it does, and the page has to be able to say so even in the
        # shipped "auto" accounting mode, where the nft counters never end up
        # being the layer being reported.
        [ -z "$ALERT_SAMPLE" ] || printf ',"alerts":%s' "$ALERT_SAMPLE"
        printf ',"offload":%s' "$ACCT_OFFLOAD"
        printf ',"pending":%s' "$pending"
        printf ',"rounds":%s' "$rounds"
        # which addresses count as the box itself: shown by the page, and the
        # first thing to look at when a client list seems to have the box in it
        printf ',"self":"'
        summary_self "$CFG_SELF"
        printf '"'
        if [ -z "$acagg" ]; then
            acagg="$STATE_DIR/ac.agg"
            app_clients /dev/null > "$acagg" || acagg=/dev/null
        fi
        printf ',"querylog":"'
        json_escape "$CFG_QUERYLOG"
        printf '"'
        # Preserve the previous selection order, including ties. Index the
        # maximum in each block so large catalogues need no full rescan per row.
        awk -F'\t' -v acagg="$acagg" -v leases="$STATE_DIR/devices.tsv" \
            -v top="$CFG_TOP_APPS" -v client_top="$CFG_TOP_CLIENTS" \
            -v clients="$STATE_DIR/clients.tsv" -v coverage="$coverage" -v counters="$STATE_DIR/stat.tsv" "$SUMMARY_AWK$DEVICE_AWK"'
          function best_in(first,last,    p,best) {
              best=first
              for (p=first+1;p<=last;p++) if (val[p]>val[best]) best=p
              return best
          }
          BEGIN {
              while ((getline l < acagg) > 0) {
                  split(l, f, "\t")
                  if (f[1] == "" || !amount(f[2]) || !amount(f[3])) continue
                  acn[f[1]] = f[2] + 0; acb[f[1]] = f[3] + 0; act[f[1]] = f[4]
              }
              close(acagg)
              # Use the same verified identity snapshot for both lists.
              while ((getline l < leases) > 0) {
                  if (split(l,f,"\t")!=4 || f[1]=="" || !valid_mac(f[2])) continue
                  lname[f[1]]=f[3]
                  mac[f[1]]=f[2]
              }
              close(leases)
              # Keep billing address-keyed. Merge verified dual-stack devices
              # for display only and retain the busiest address as the label.
              while ((rc=getline l < clients) > 0) {
                  split(l,f,"\t")
                  if (!f[1] || !amount(f[2])) { invalid=1; break }
                  id=(f[1] in mac)?mac[f[1]]:f[1]
                  total[id]+=f[2]; bytes+=f[2]
                  if (f[2]+0>peak[id]) { primary[id]=f[1]; peak[id]=f[2]+0 }
              }
              close(clients)
              if (rc<0 || !amount(sprintf("%.0f",bytes+0))) invalid=1
              if (!invalid) for (id in total) if (total[id]>0) {
                  nc++; cip[nc]=primary[id]; cby[nc]=total[id]
              }
              printf ",\"client_coverage\":\"%s\",\"apps\":[",(invalid?"unavailable":coverage)
              # The names below are not applications at all.  They are the last
              # resort of the attribution - what the protocol and port alone said
              # about a flow whose destination never got a name - and together they
              # carried about a third of the attributed traffic.  Listed among the
              # applications they read as if an app called "SSL/TLS" had been used,
              # so the page is told which of these rows are protocol buckets.
              npb = split("SSL/TLS QUIC HTTP DNS STUN RTSP RTMP Email ICMP SSH Telnet FTP RDP SMB MQTT RADIUS SIP L2TP PPTP IPSec MSSQL MySQL PostgreSQL Redis NTP SNMP DHCP Other", pbl, " ")
              for (pi = 1; pi <= npb; pi++) proto[pbl[pi]] = 1
              n = 0
          }
          {
              if ($1=="" || !amount($2) || !amount($3)) next
              t = $2 + $3
              total_up += $2; total_down += $3
              if ($1=="Other") other += t
              if (t <= 0) next
              n++; key[n] = $1; val[n] = t; upv[n] = $2; dnv[n] = $3
          }
          END {
              k = (n < top) ? n : top
              width = (n > 96 && k > 4) ? 32 : n
              if (width && width<n) {
                  for (b=width+1;b<=n;b+=width)
                      winner[b]=best_in(b,(b+width-1<n ? b+width-1 : n))
              }
              for (i = 1; i <= k; i++) {
                  end = (int((i-1)/width)+1)*width
                  m = best_in(i,(end<n ? end : n))
                  for (b=end+1;b<=n;b+=width)
                      if (val[winner[b]] > val[m]) m = winner[b]
                  if (m != i) {
                      tv = val[i]; val[i] = val[m]; val[m] = tv
                      tk = key[i]; key[i] = key[m]; key[m] = tk
                      tu = upv[i]; upv[i] = upv[m]; upv[m] = tu
                      td = dnv[i]; dnv[i] = dnv[m]; dnv[m] = td
                      if (m>end) {
                          b=int((m-1)/width)*width+1
                          winner[b]=best_in(b,(b+width-1<n ? b+width-1 : n))
                      }
                  }
                  who = act[key[i]]; wb = acb[key[i]]
                  disp = (who in lname) ? lname[who] : who
                  if (i > 1) printf ","
                  printf "{\"name\":\"%s\",\"down\":%.0f,\"up\":%.0f,\"clients\":%.0f,\"top\":\"%s\",\"top_bytes\":%.0f%s}",
                         label(key[i]), dnv[i], upv[i], acn[key[i]], label(disp), wb, (key[i] in proto) ? ",\"proto\":1" : ""
              }
              # Reuse the same device names and validated application totals.
              printf "],\"clients\":["
              n = nc+0
              k = (n < client_top) ? n : client_top
              for (i = 1; i <= k; i++) {
                  m = i
                  for (j = i + 1; j <= n; j++) if (cby[j] > cby[m]) m = j
                  if (m != i) { tb = cby[i]; cby[i] = cby[m]; cby[m] = tb
                                ti = cip[i]; cip[i] = cip[m]; cip[m] = ti }
                  disp = (cip[i] in lname) ? lname[cip[i]] : cip[i]
                  if (i > 1) printf ","
                  printf "{\"ip\":\"%s\",\"name\":\"%s\",\"bytes\":%.0f}", label(cip[i]), label(disp), cby[i]
              }
              printf "],\"totals\":{\"down\":%.0f,\"up\":%.0f,\"other\":%.0f",total_down,total_up,other
              # Legacy files may contain just one zero on the first line.
              if ((getline l < counters)>0) {
                  split(l,counts,"\t")
                  for (i=1;i<=4;i++) if (!amount(counts[i])) counts[i]=0
                  printf ",\"exact\":%.0f,\"any\":%.0f,\"bucket\":%.0f,\"residual\":%.0f", counts[1],counts[2],counts[3],counts[4]
              }
              close(counters)
              if (!invalid) printf ",\"client_bytes\":%.0f,\"client_count\":%d",bytes+0,nc+0
          }' "$totals" 2>/dev/null || return 1
        printf ',"router":%s' "$router"
        printf '}}\n'
    } > "$STATE_DIR/summary.json.new" 2>/dev/null \
        && mv -f "$STATE_DIR/summary.json.new" "$STATE_DIR/summary.json"
}

# ---------------------------------------------------------------- main
run() {
    load_config
    [ "$CFG_ENABLED" = "1" ] || { log "disabled by uci"; return 0; }
    # The lock belongs to the shell open file description. A second
    # collector cannot reset a live scan claim or promote a second hour.
    mkdir -p "$STATE_DIR" || return 1
    exec 9>>"$STATE_DIR/collector.lock"
    # A live writer (including an orphaned archive commit) keeps the
    # lock. Give short-lived helpers a bounded interval to exit on reload.
    python3 -BS "$SELF_DIR/hourly.py" lock || return 1
    WORKER_PID=; WORKER_DIR=; NATIVE_MODE=compare; NATIVE_SKIP=0
    clear_native
    trap 'worker_stop' EXIT
    trap 'exit 0' TERM INT
    collect_rounds
}

# Read the wall clock once. Both date forms below only format that fixed
# epoch, even if the process is descheduled across a local hour boundary.
sample_clock() {
    SAMPLE_HOUR=
    SAMPLE_AT=$(date +%s 2>/dev/null) || SAMPLE_AT=0
    if ! summary_uint "$SAMPLE_AT" || [ "$SAMPLE_AT" = 0 ]; then
        SAMPLE_AT=0
        return 0
    fi
    # Some date implementations require options before the format.
    SAMPLE_HOUR=$(date +%Y-%m-%dT%H -d "@$SAMPLE_AT" 2>/dev/null ||
                  date -d "@$SAMPLE_AT" +%Y-%m-%dT%H 2>/dev/null) || SAMPLE_HOUR=
}

collect_rounds() {
    init_state
    rm -f "$STATE_DIR/window.json" "$STATE_DIR/window.state" "$STATE_DIR/window.tsv"
    identification_mode
    sample_clock
    check_month || return 1
    [ -d "$STATE_DIR/arch/pending" ] || auto_purge
    log "started: interval=${CFG_INTERVAL}s lan4=$CFG_LAN4 lan6=$CFG_LAN6"

    # Publish a snapshot before doing any real work, so that the page reflects
    # the collector starting rather than staying empty until the first round
    # finishes.  This also makes "no snapshot at all" mean exactly one thing:
    # the service is not running.  Without it, a collector that starts and then
    # stalls in its first round looks identical to one that never started, which
    # is the state that is hardest to tell apart from the outside.
    # Only consume nft counters after poll_ct. Consuming the recovery
    # baseline here would leave the first poll without a client delta.
    # The interface counters are read before anything publishes a snapshot, so
    # that even the very first one carries the total the box really carried
    # rather than an empty one the page would have to explain.
    iface_account
    publish_live_env
    if [ -n "$SAMPLE_HOUR" ]; then
        [ -f "$STATE_DIR/hour" ] || printf '%s\n' "$SAMPLE_HOUR" > "$STATE_DIR/hour"
    fi
    publish_round "$SAMPLE_AT" "$SAMPLE_HOUR"

    local hour last_hour now retry=0
    # A reload continues the same state. Restarting this counter at 1
    # makes a completed scan indistinguishable from an older snapshot.
    read -r ROUNDS < "$STATE_DIR/rounds" || ROUNDS=0
    case "$ROUNDS" in ''|0*|*[!0-9]*|????????????????*) ROUNDS=0 ;; esac
    last_hour=
    [ ! -r "$STATE_DIR/hour" ] || IFS= read -r last_hour < "$STATE_DIR/hour" || :
    while :; do
        round_options
        refresh_lan6
        sample_clock
        if ! check_month; then
            log "monthly reset pending, retrying"
            sleep 5 9>&-
            continue
        fi
        if [ "$MONTH_RESET" = 1 ]; then last_hour=$SAMPLE_HOUR; retry=0; fi
        poll_ct "$SAMPLE_AT"
        # the counters are read before classify(): they are what the client
        # totals come from, and reading them first keeps a rule rebuild from
        # swallowing the round
        account_clients
        # The authoritative total is read in the same round as the attribution it
        # is published beside, so that the share the page shows describes one
        # window rather than two.
        iface_account
        poll_alerts
        WINDOW_FILE=
        if [ "$WINDOW_OK" = 1 ] && (umask 077; : > "$STATE_DIR/window.tsv"); then
            WINDOW_FILE="$STATE_DIR/window.tsv"
        fi
        CLIENT_CT_OK=0
        # The no-delta branch of classify needs no identity or DNS hints.
        # Let the same interpreter publish its validated empty window.
        if [ "$CT_CONTIGUOUS" = 1 ] && [ -n "$WINDOW_FILE" ] && [ ! -s "$STATE_DIR/flow.delta" ]; then
            if classify; then
                CLIENT_CT_OK=1
                identify --idle-window "$CFG_INTERVAL"
            else
                identify
            fi
            resolve_names
        else
            identify
            resolve_names
            if classify; then CLIENT_CT_OK=$CT_CONTIGUOUS; fi
        fi
        if [ "$CLIENT_CT_OK" != 1 ] || [ -z "$WINDOW_FILE" ] || [ "$WINDOW_DONE" = failed ] ||
           { [ "$WINDOW_DONE" != 1 ] &&
             ! publish_window; }; then
            rm -f "$STATE_DIR/window.json" "$STATE_DIR/window.state"
        fi
        rm -f "$STATE_DIR/window.tsv" "$STATE_DIR/active-dns.tsv" "$STATE_DIR/active-names.tsv" \
            "$STATE_DIR/active-dns.tsv.new" "$STATE_DIR/active-names.tsv.new"
        ROUND_HINTS=
        ROUND_LABELS=
        WINDOW_FILE=
        # what the one-second sampler needs: the same counters this round read,
        # and the same decision about which layer is authoritative
        publish_live_env
        collect_npu
        now=$SAMPLE_AT
        hour=$SAMPLE_HOUR
        [ "$now" = 0 ] || record_sample "$now"
        if [ "$retry" -gt 0 ]; then
            retry=$((retry - 1))
        elif [ -d "$STATE_DIR/arch/pending" ] ||
             { [ -n "$hour" ] && [ "$hour" != "$last_hour" ]; }; then
            if roll_hour "$hour" "$now"; then
                read -r last_hour < "$STATE_DIR/hour" || last_hour=$hour
            else
                log "hourly commit incomplete, retaining live counters for retry"
                retry=5
            fi
        fi
        ROUNDS=$(( ${ROUNDS:-0} + 1 ))
        printf '%s\n' "$ROUNDS" > "$STATE_DIR/rounds"
        publish_round "$now" "$hour"
        # Website fetching is independent of accounting and requires no settings.
        # One asynchronous pass per minute; the runner locks and times out itself.
        if [ "$((now - ${SITE_ICONS_AT:-0}))" -ge 60 ]; then
            SITE_ICONS_AT=$now
            /bin/sh /usr/share/traffic/website-icons.sh 9>&- >/dev/null 2>&1 &
        fi
        # The independent realtime worker publishes at most once a second.
        # Sample the cached peak on each tick without starting another worker.
        #
        # The deadline is taken from the START of the round, not from the end of
        # the previous tick.  Sleeping a fixed second AFTER the sampler made every
        # tick 1s + whatever the sampler cost: at about a second per sample the
        # meter moved only every two seconds, and the round - which is supposed to
        # be CFG_INTERVAL seconds - silently took twice as long, so the history
        # and the rates were built on an interval nobody had configured.
        tick=0
        round_at=
        if peak_clock; then round_at=$live_ms; fi
        PEAK_D=0; PEAK_U=0; PEAK_N=0
        # Bring the last scan close to midnight, then wake for the new
        # period. Use local wall time even in non-whole-hour time zones.
        ticks=$CFG_INTERVAL
        case "$hour" in
            ????-??-2[89]T23|????-??-3[01]T23)
                clock=$(date +%H%M%S 2>/dev/null) || clock=
                case "$clock" in
                    23[0-5][0-9][0-5][0-9])
                        clock=${clock#23}
                        left=$((3599 - (1${clock%??} - 100) * 60 - (1${clock#??} - 100)))
                        [ "$left" -gt 0 ] || left=1
                        [ "$left" -ge "$ticks" ] || ticks=$left ;;
                    00????) ticks=1 ;;
                esac ;;
        esac
        while [ "$tick" -lt "$ticks" ]; do
            # realtime.sh is an independent procd instance; this loop reads
            # its cached result for the existing coarse history peak only.
            # The one-second sample is the only reading fine enough to see a
            # burst.  A gigabit speed test lasting a second is a tenth of a
            # round, so a round average can only ever show a tenth of it - which
            # is how a 991 Mbps test was published as a peak of 12.9 MiB/s.  Keep
            # the maximum of this round and its sample count here; record_peak
            # folds them into the minute bucket the chart reads.
            peak_read
            tick=$((tick + 1))
            wait_s=1
            if [ -n "$round_at" ] && peak_clock && [ "$live_ms" -ge "$round_at" ]; then
                # Integer sleep only. Never sleep longer than one tick.
                [ $((live_ms - round_at)) -lt $((tick * 1000)) ] || wait_s=0
            else
                round_at=
            fi
            [ "$wait_s" -gt 0 ] && sleep "$wait_s" 9>&-
        done
        # the maximum of this round, folded into its minute bucket
        record_peak
    done
}

run
