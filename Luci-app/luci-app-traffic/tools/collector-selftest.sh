#!/bin/bash
# collector-selftest.sh - offline regression for luci-app-traffic's collector.
#
# Runs the actual collector and log decoder against synthetic DNS replies,
# conntrack snapshots and small application/category tables.
#   1. exact host name wins over a suffix       (music.163.com not 163.com)
#   2. plain suffix hit                          (www.taobao.com -> Taobao)
#   3. longest suffix wins                       (deep.cdn.example.com -> Deep,
#                                                 not the shorter example.com)
#   4. multi-label suffix needs no public suffix list
#                                                (a.bar.co.uk -> Foo Bar UK)
#   5. category suffix hit                       (x.fastly.net -> CDN)
#   6. nothing in either table -> the site itself (shop.unknownsite.org)
#   7. another client resolving 9.9.9.9 must not name this connection
#   8. no DNS answer, protocol bucket            (443/tcp -> SSL/TLS, 443/udp ->
#                                                 QUIC, 554/tcp -> RTSP)
#   9. the same address:port over tcp and udp counted separately
#  10. router-originated traffic kept out of the application list
#  11. the catalogue is read only for new host names, and a changed catalogue
#      invalidates the cached name map
#  12. the box's own LAN addresses are not clients, whether v4 or v6, while a
#      real client on the same prefixes still is
#  13. an older state schema rebuilds the running totals instead of keeping a
#      row that must no longer exist, and a matching one does not
#  14. the box addresses are found without being configured, which is the path
#      the router actually takes
#
#   bash collector-selftest.sh
set -u

SELF="$(cd "$(dirname "$0")" && pwd)"

# Windows ships same-named tools that do not accept the same arguments -
# sort.exe and timeout.exe among them - and on this machine
# /c/WINDOWS/system32 precedes everything else in PATH, so collector.sh's
# `acct_hosts | sort -u` failed with "-uThe system cannot find the file
# specified." and the host list came back empty: no per-client nft rules, no
# counters, an empty clients.tsv.  MSYS does provide coreutils sort, so the
# MSYS directories go first and the POSIX behaviour this suite assumes is
# restored.  `timeout` cannot be fixed this way - MSYS ships none - which is
# why the nft phase supplies its own shim.
PATH="/usr/bin:/bin:$PATH"
export PATH
# COLLECTOR_SRC points every phase at another revision of the collector: an
# assertion that cannot be made to fail on the code it was written against
# proves nothing, and the only honest way to check that is to run it there.
COLLECTOR="${COLLECTOR_SRC:-$(cd "$SELF/.." && pwd)/root/usr/share/traffic/collector.sh}"
# The collector's live-counter schema, read from the collector rather than written
# out here.  A phase that seeds a counter file has to also seed a matching version,
# or init_state() treats the state as older and drops exactly what was seeded -
# which is how the WAN baseline phase first failed.  Deriving it means the next
# bump cannot silently break these phases.
SCHEMA=$(sed -n 's/^STATE_VERSION=//p' "$COLLECTOR")
[ -f "$COLLECTOR" ] || { echo "collector.sh not found next to $SELF" >&2; exit 1; }

echo "=== sh -n ==="
# An apostrophe inside an awk comment closes the single-quoted program the shell
# is already inside - the awk program ends early, the rest of it is parsed as
# shell, and sh -n reports a syntax error far from the real cause.  It has been
# written three times in this file's history, so it gets its own check that
# names the offending line.
#
# The check tracks whether an odd number of quotes has been opened, rather than
# entering an "inawk" state and leaving it again.  The state version carried an
# exit rule that required the closing quote to be followed by a space after at
# most four spaces of indent, so every TAB-indented closer and every eight-space
# closer in this file missed it.  inawk was therefore set by the first awk
# invocation and never cleared, and from there on it reported every ordinary
# shell comment that happened to contain an apostrophe - the day's, session's,
# hour's, page's.  That made the file fail its lint, and this suite exits on
# that failure, so it never reached a single functional assertion.  Which is how
# a joined-up line in record_sample shipped and crash-looped the collector
# without any test noticing.
#
# A line that starts with # while no quoted region is open is a shell comment:
# the shell does not look inside it for quotes at all, so it can neither open
# nor close an awk program and an apostrophe in it is harmless.
apostrophes=$(awk '
    BEGIN { q = 0 }
    {
        if (!q && $0 ~ /^[[:space:]]*#/) next
        # Outside single quotes, a backslash escapes the next character
        # (including a literal apostrophe in a shell case pattern).
        # Inside single quotes even a backslash cannot escape a quote.
        comment = ($0 ~ /^[[:space:]]*#/)
        for (i = 1; i <= length($0); i++) {
            c = substr($0, i, 1)
            if (!q && c == "\\") { i++; continue }
            if (c != "\047") continue
            if (comment && q) {
                printf "  line %d: %s\n", NR, $0
                hits++
            }
            q = !q
        }
    }
    END { exit (hits > 0 ? 1 : 0) }
' "$COLLECTOR")
if [ -n "$apostrophes" ]; then
    echo "FAIL: apostrophe inside an awk comment closes the program early:" >&2
    echo "$apostrophes" >&2
    exit 1
fi
echo "no apostrophes inside awk programs"
if ! sh -n "$COLLECTOR"; then
    # A syntax error makes every later assertion meaningless, so stop here
    # rather than printing a wall of failures.  This is the check that catches
    # an apostrophe inside an awk comment, which closes the single-quoted awk
    # program the shell is already inside.
    echo "FAIL: collector.sh does not parse - aborting" >&2
    exit 1
fi
echo "collector syntax OK"

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/collector-bin" "$T/blocked" || exit 1
# Do not discover or change the runner's firewall or network interfaces.
# Only phases with explicit fixtures can resolve nft or ip.
for tool in awk basename bash cat chmod cmp cp cut date dd diff dirname env expr find grep head \
            ln ls md5sum mkdir mktemp mv paste printf python3 readlink rm sed seq sh \
            sleep sort stat tail tee timeout touch tr uniq wc; do
    path=$(type -P "$tool") || continue
    ln -s "$path" "$T/collector-bin/$tool" || exit 1
done
PATH="$T/collector-bin"
export PATH

# Generate real AGH wire answers so the production decoder is exercised.
python3 - > "$T/ql" <<'PYTHON'
import base64, json, socket, struct
for i, name in enumerate(['music.163.com', 'www.taobao.com', 'x.fastly.net', 'deep.cdn.example.com',
                          '', '', 'a.bar.co.uk', 'shop.unknownsite.org', 'example.org', 'WWW.MEITUAN.COM'], 1):
    if not name:
        continue
    labels = b''.join(bytes([len(x)]) + x.encode() for x in name.split('.'))
    wire = struct.pack('!6H', 1, 0x8180, 1, 1, 0, 0) + labels + struct.pack('!BHHHHHIH', 0, 1, 1, 0xc00c, 1, 1, 600, 4) + bytes([i]*4)
    print(json.dumps(dict(IP='192.168.2.139' if i == 9 else '192.168.2.138', QH=name, Answer=base64.b64encode(wire).decode())))
PYTHON

# <name> <TAB> <key> <TAB> H|S   (H = exact host name, S = suffix match)
{
    printf 'NetEase Music\tmusic.163.com\tH\n'
    printf 'NetEase\t163.com\tS\n'
    printf 'Taobao\ttaobao.com\tS\n'
    printf 'Deep\tcdn.example.com\tS\n'
    printf 'Example\texample.com\tS\n'
    printf 'Foo Bar UK\tbar.co.uk\tS\n'
    printf 'Example Org\texample.org\tS\n'
    printf 'Meituan\tmeituan.com\tS\n'
} > "$T/apps.tsv"
printf '# category<TAB>suffix\nCDN\tfastly.net\nAds\tdoubleclick.net\n' > "$T/categories.tsv"

# One flow per line.  $6 is the client->server counter (upload) and $7 the
# server->client counter (download), matching the order the collector reads.
cat > "$T/ct" <<'EOF'
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=1.1.1.1 sport=1001 dport=443 packets=1 bytes=100 tos=0 src=1.1.1.1 dst=192.168.2.138 sport=443 dport=1001 packets=1 bytes=1000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=2.2.2.2 sport=1002 dport=443 packets=1 bytes=200 tos=0 src=2.2.2.2 dst=192.168.2.138 sport=443 dport=1002 packets=1 bytes=2000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=3.3.3.3 sport=1003 dport=443 packets=1 bytes=300 tos=0 src=3.3.3.3 dst=192.168.2.138 sport=443 dport=1003 packets=1 bytes=3000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=4.4.4.4 sport=1004 dport=443 packets=1 bytes=400 tos=0 src=4.4.4.4 dst=192.168.2.138 sport=443 dport=1004 packets=1 bytes=4000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=5.5.5.5 sport=1005 dport=443 packets=1 bytes=500 tos=0 src=5.5.5.5 dst=192.168.2.138 sport=443 dport=1005 packets=1 bytes=5000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 udp 17 119 ESTABLISHED src=192.168.2.138 dst=5.5.5.5 sport=1006 dport=443 packets=1 bytes=600 tos=0 src=5.5.5.5 dst=192.168.2.138 sport=443 dport=1006 packets=1 bytes=6000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=6.6.6.6 sport=1007 dport=554 packets=1 bytes=700 tos=0 src=6.6.6.6 dst=192.168.2.138 sport=554 dport=1007 packets=1 bytes=7000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=7.7.7.7 sport=1008 dport=443 packets=1 bytes=800 tos=0 src=7.7.7.7 dst=192.168.2.138 sport=443 dport=1008 packets=1 bytes=8000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=8.8.8.8 sport=1009 dport=443 packets=1 bytes=900 tos=0 src=8.8.8.8 dst=192.168.2.138 sport=443 dport=1009 packets=1 bytes=9000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=9.9.9.9 sport=1010 dport=443 packets=1 bytes=1000 tos=0 src=9.9.9.9 dst=192.168.2.138 sport=443 dport=1010 packets=1 bytes=10000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.138 dst=10.10.10.10 sport=1011 dport=443 packets=1 bytes=1100 tos=0 src=10.10.10.10 dst=192.168.2.138 sport=443 dport=1011 packets=1 bytes=11000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.1.6 dst=45.149.157.234 sport=1012 dport=443 packets=1 bytes=800 tos=0 src=45.149.157.234 dst=192.168.1.6 sport=443 dport=1012 packets=1 bytes=8000 tos=0 [ASSURED] mark=0 zone=0 use=2
EOF

# Run the collector until it has finished one whole round, then stop it.
#
# A fixed timeout cannot express this.  A round costs a handful of forks per
# stage, so on a slow or loaded host a single round can outlast any budget worth
# writing - and when it does, the collector is killed halfway through and the
# assertion fails for a reason that has nothing to do with the code.  That is
# exactly what made phases 15, 17, 18 and 19 fail intermittently here.
#
# collected_at is written by the last stage of a round, so a change in it means
# the round is complete.  The timeout stays as a safety net for a collector that
# wedges before writing anything.
run_collector() {
    local cap="${1:-30}"; shift
    collect "$T/state" "$T/data" "$T/ct" "$T/ql" "$cap" "$@"
}

# The same, against a state directory of its own, so a phase that needs a clean
# slate does not have to disturb the one the earlier assertions built up.
run_collector_at() {
    local cap="${1:-30}" st="$2" da="$3" ct="$4" ql="$5"; shift 5
    collect "$st" "$da" "$ct" "$ql" "$cap" "$@"
}

snapshot_at() { sed -n 's/.*"collected_at":\([0-9]*\).*/\1/p' "$1" 2>/dev/null; }
# Completed rounds, not collected_at: the collector now writes a snapshot as soon
# as it starts, so collected_at changes before any work is done.  Waiting on the
# round counter is what "one whole round has finished" actually means.
rounds_at() { sed -n 's/.*"rounds":\([0-9]*\).*/\1/p' "$1" 2>/dev/null; }

collect() {
    local st="$1" da="$2" ct="$3" ql="$4" cap="$5"; shift 5
    local before pid i at
    # Empty means "no snapshot yet", which is round 0, not "a round finished":
    # the collector publishes a snapshot at startup with rounds=0, so waiting for
    # the value to merely differ would return before the first round has run.
    before=$(rounds_at "$st/summary.json")
    case "$before" in ''|*[!0-9]*) before=0 ;; esac

    # Started directly rather than under timeout.  Wrapping it meant killing a
    # wrapper and hoping the signal reached the collector; when it did not, the
    # survivor kept collecting in the same state directory, advanced the round
    # counter by itself, and the next phase saw "a round finished" that its own
    # collector had not run - so that run was killed before doing any work.  That
    # is what made phases 15 to 19 fail intermittently for so long.  The bound on
    # the wait below is what timeout used to provide.
    # Generic attribution cases have no WAN. Interface cases override these
    # fixtures explicitly; never accidentally measure the CI host interface.
    env TRAFFIC_PROC_NET_DEV=/nonexistent TRAFFIC_PROC_NET_ROUTE=/nonexistent TRAFFIC_PROC_NET_ROUTE6=/nonexistent "$@" UCI=/bin/true CT="$ct" TRAFFIC_QUERYLOG="$ql" \
      TRAFFIC_LAN4=192.168.2. TRAFFIC_INTERVAL=2 TRAFFIC_DATADIR="$da" \
      TRAFFIC_APPMAP="$T/apps.tsv" TRAFFIC_CATEGORIES="$T/categories.tsv" \
      STATE_DIR="$st" SELF_DIR="$(cd "$SELF/../root/usr/share/traffic" && pwd)" \
      sh "$COLLECTOR" >/dev/null 2>&1 &
    pid=$!

    i=0
    while [ "$i" -lt $((cap * 5)) ]; do
        at=$(rounds_at "$st/summary.json")
        case "$at" in ''|*[!0-9]*) at=0 ;; esac
        [ "$at" -gt "$before" ] && break
        sleep 0.2
        i=$((i + 1))
    done

    # Stop it for real before the next phase touches the same state: signal it,
    # wait for it to go, and then pause briefly, because a command it had already
    # started (the resolver appends to the name map) outlives the shell and would
    # otherwise still be writing while the next phase reads.
    kill "$pid" 2>/dev/null
    i=0
    while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 60 ]; do
        sleep 0.1
        i=$((i + 1))
    done
    kill -9 "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    sleep 0.3
    return 0
}

run_collector 30 TRAFFIC_SELF=192.168.1.6

echo
echo "--- totals ---"
cat "$T/state/totals.tsv"
echo "--- router ---"; cat "$T/state/router.tsv"
echo "--- stat  ---"; cat "$T/state/stat.tsv"
echo "--- namemap (host, kind, name) ---"; cat "$T/state/namemap.tsv"

echo
echo "=== 断言 ==="
fail=0
row() { awk -F'\t' -v n="$1" '$1==n {print $2"/"$3}' "$T/state/totals.tsv"; }
nm()  { awk -F'\t' -v h="$1" '$1==h {print $2" "$3}' "$T/state/namemap.tsv"; }
chk() { if [ "$2" = "$3" ]; then echo "PASS: $1"; else echo "FAIL: $1 (expect '$2', got '$3')"; fail=1; fi; }

chk "1  精确主机名优先于后缀"            "100/1000"   "$(row 'NetEase Music')"
chk "1a 同一后缀下的其他域归其自身"       ""           "$(row 'NetEase')"
chk "2  普通后缀命中"                    "200/2000"   "$(row 'Taobao')"
chk "3  最长后缀优先 (cdn.example.com)"  "400/4000"   "$(row 'Deep')"
chk "3a 短后缀未抢走长后缀的流量"         ""           "$(row 'Example')"
chk "4  多标签后缀 (bar.co.uk)"          "800/8000"   "$(row 'Foo Bar UK')"
chk "5  类别后缀命中 -> CDN"             "300/3000"   "$(row 'CDN')"
chk "6  无表项 -> 站点自身域名"           "900/9000"   "$(row 'unknownsite.org')"
chk "7  其他客户端的应答不参与归属"        "" "$(row 'Example Org')"
chk "7b 大写主机名归一化后仍命中"          "1100/11000" "$(row 'Meituan')"
chk "8a 无 DNS + tcp/443 -> SSL/TLS"     "1500/15000" "$(row 'SSL/TLS')"
chk "8b 无 DNS + udp/443 -> QUIC"        "600/6000"   "$(row 'QUIC')"
chk "8c 无 DNS + tcp/554 -> RTSP"        "700/7000"   "$(row 'RTSP')"
chk "10 隧道流单独统计"                   "8800"       "$(cat "$T/state/router.tsv")"
chk "11 三类计数合计 = 客户端总量"         "72600"      "$(awk -F'\t' '{s+=$1+$2+$3+$4} END{print s+0}' "$T/state/stat.tsv")"
chk "11a 命名(同客户端 DNS)"              "38500"      "$(cut -f1 "$T/state/stat.tsv")"
chk "11b 命名(其他客户端 DNS)"            "0"      "$(cut -f2 "$T/state/stat.tsv")"
chk "11c 分类归入"                        "3300"       "$(cut -f3 "$T/state/stat.tsv")"
chk "11d 其他（协议桶）"                  "30800"      "$(cut -f4 "$T/state/stat.tsv")"
chk "12 隧道未混入应用列表"               "10"         "$(grep -c . "$T/state/totals.tsv")"
# read a field out of the snapshot's totals object only - a bare grep for
# "down": would also match every per-application entry
tot() { grep -o '"totals":{[^}]*}' "$T/state/summary.json" | grep -o "\"$1\":[0-9]*" | cut -d: -f2; }
chk "13 快照 totals.down"                 "66000"      "$(tot down)"
chk "13a 快照 totals.up"                  "6600"       "$(tot up)"
chk "13b 快照 totals.router"              "8800"       "$(tot router)"

echo
echo "=== 名称缓存（resolve-on-insert）==="
chk "14 namemap 记录精确命中"             "app NetEase Music" "$(nm 'music.163.com')"
chk "14a namemap 记录最长后缀命中"         "app Deep"          "$(nm 'deep.cdn.example.com')"
chk "14b namemap 记录类别归入"             "cat CDN"           "$(nm 'x.fastly.net')"
chk "14c namemap 记录站点兜底"             "site unknownsite.org" "$(nm 'shop.unknownsite.org')"
chk "14d namemap 未收录无关主机"           ""                  "$(nm 'not.in.the.map')"
chk "14e namemap 键已归一化为小写"         "app Meituan"       "$(nm 'www.meituan.com')"
# the catalogue was already read once; without new host names it must not grow
nm_before=$(grep -c . "$T/state/namemap.tsv")

echo
echo "=== 吞吐时间序列（两级粒度）==="
# every round records one point, so the two tiers must agree with the totals
chk "16 series10 点与 totals 自洽（下行）"  "66000" "$(awk -F'\t' '{s+=$2} END{print s+0}' "$T/state/series10.tsv")"
chk "16a series10 点与 totals 自洽（上行）" "6600"  "$(awk -F'\t' '{s+=$3} END{print s+0}' "$T/state/series10.tsv")"
chk "16b 至少记录了 1 个采样点"             "yes"   "$(awk 'END{print (NR>=1)?"yes":"no"}' "$T/state/series10.tsv")"
chk "16c minute 累加器对齐整分钟"           "0"     "$(( $(sed -n '1p' "$T/state/minute.tsv") % 60 ))"

echo
echo "=== 目录变更必须让缓存失效 ==="
# Rewrite the application table (a different size, as a real upgrade would be)
# and point the suffix at a new name: the cached answer has to be replaced.
{
    printf 'NetEase Music\tmusic.163.com\tH\n'
    printf 'NetEase\t163.com\tS\n'
    printf 'Taobao\ttaobao.com\tS\n'
    printf 'Deep CDN\tcdn.example.com\tS\n'
    printf 'Example\texample.com\tS\n'
    printf 'Foo Bar UK\tbar.co.uk\tS\n'
    printf 'Example Org\texample.org\tS\n'
    printf 'Meituan\tmeituan.com\tS\n'
    printf 'Fastly\tfastly.net\tS\n'
} > "$T/apps.tsv"
# also stage a finished minute, so the next run has to fold it into the day tier
printf '%s\n%s\n%s\n' "$(( $(date +%s) / 60 * 60 - 60 ))" 4242 424 > "$T/state/minute.tsv"
run_collector 30
chk "15 目录变更后 namemap 重新解析"       "app Fastly"        "$(nm 'x.fastly.net')"
chk "15a 目录变更后长后缀重新解析"         "app Deep CDN"      "$(nm 'deep.cdn.example.com')"
chk "15b 缓存未被重复追加"                 "$nm_before"        "$(grep -c . "$T/state/namemap.tsv")"
# Asserting that the seeded minute is present, rather than that it is the last
# row: if the run happens to span a real minute boundary the collector also
# flushes the minute that just ended, so the seeded row is no longer last.  That
# took a few percent of runs to fail, which is not a property worth asserting.
chk "17 跨分钟后上一分钟落盘 series60"     "1"                 "$(awk -F'\t' '$2==4242 && $3==424 { n++ } END { print n + 0 }' "$T/data/series60.tsv")"
chk "17a series60 只保留完整分钟"          "0"                 "$(( $(awk -F'\t' 'END{print $1}' "$T/data/series60.tsv") % 60 ))"
# the conntrack snapshot is unchanged since the first run, so these rounds carry
# no traffic at all - and a quiet round must still get a point, otherwise the
# chart would show a hole instead of zero
chk "17b 无流量轮次记录为 0 点"            "yes"               "$(awk -F'\t' '$2=="0" && $3=="0" {print "yes"; exit}' "$T/state/series10.tsv" | grep -q . && echo yes || echo no)"

echo
echo "=== 冷数据窗口上限 ==="
# shrink the day tier to 3 points and pre-fill it: the oldest must be dropped
printf '1\t1\t1\n2\t2\t2\n3\t3\t3\n4\t4\t4\n5\t5\t5\n' > "$T/data/series60.tsv"
printf '%s\n%s\n%s\n' "$(( $(date +%s) / 60 * 60 - 60 ))" 77 7 > "$T/state/minute.tsv"
run_collector 30 TRAFFIC_SERIES_COLD=180
chk "18 series60 裁剪到上限（3 点）"       "3"                 "$(grep -c . "$T/data/series60.tsv")"
# Same reasoning as 17: the invariant is that trimming dropped the oldest
# points, not which row happens to be last when the run spans a minute boundary.
chk "18a 保留的是最新点而非最旧点"         "0"                 "$(awk -F'\t' '($2==1 && $3==1) || ($2==2 && $3==2) { n++ } END { print n + 0 }' "$T/data/series60.tsv")"

# an idle minute is data too: skipping it would compress the chart's time axis,
# because the points are spaced by index.  A minute of its own (-120) keeps the
# point distinct from the one phase 18 wrote when both runs happen inside the
# same wall-clock minute.
printf '%s\n%s\n%s\n' "$(( $(date +%s) / 60 * 60 - 120 ))" 0 0 > "$T/state/minute.tsv"
run_collector 30 TRAFFIC_SERIES_COLD=180
chk "18b 空闲的一分钟仍会落盘"             "0/0"               "$(awk -F'\t' 'END{print $2"/"$3}' "$T/data/series60.tsv")"
chk "18c 空闲点也受窗口上限约束"           "3"                 "$(grep -c . "$T/data/series60.tsv")"

echo
echo "=== 按需解析（页面打开时不等节流窗口）==="
# a fresh resolve timestamp means the throttle would normally hold this host
# name back; the page asks for it now by dropping the flag
printf '%s\n' "$(date +%s)" > "$T/state/nmtime"
python3 - "$T/state/identity.json" <<'PYTHON'
import json, sys, time
state = json.load(open(sys.argv[1]))
state['logs'].append(['192.168.2.138', 'newhost.meituan.com', '10.20.30.40', time.time()+300])
with open(sys.argv[1], 'w') as stream:
    json.dump(state, stream)
PYTHON
printf '1\n' > "$T/state/pending"
# The throttle window has to outlast the run or this phase cannot mean anything.
# CFG_RESOLVE defaults to 30 and run_collector was asked for 30 seconds, so the
# window expired while the collector was still running and the name resolved -
# the assertion expected the opposite and had presumably been red since the day
# it was written.  Widening the window to an hour makes the run sit well inside
# it, so "the throttle held the name back" is a statement about the throttle and
# not about how long this phase happened to take.
run_collector 30 TRAFFIC_RESOLVE=3600
chk "19 节流生效：新主机名暂不解析"        ""                  "$(nm 'newhost.meituan.com')"
chk "19a 待解析数量会上报"                 "1"                 "$(sed -n '1p' "$T/state/pending")"
: > "$T/state/resolve.now"
# resolve.now has to beat the throttle, so it is checked against the same wide
# window that just held the name back
run_collector 30 TRAFFIC_RESOLVE=3600
chk "19b resolveNow 让页面立刻拿到名称"    "app Meituan"       "$(nm 'newhost.meituan.com')"
chk "19c 标记被消费后清除"                 "no"                "$( [ -f "$T/state/resolve.now" ] && echo yes || echo no )"
chk "19d 解析完成后待解析归零"             "0"                 "$(sed -n '1p' "$T/state/pending")"

echo
echo "=== 路由器自身地址不计入客户端 ==="
# The box runs a proxy, so its own LAN address sources a pile of outbound
# connections.  Counted as a client, "192.168.2.1" sat at the top of the list
# with 39 MB against it, and the same for its v6 address.  A real v6 client is
# in the fixture too, so passing here cannot be explained by the LAN-prefix rule
# rather than by the self set: .0050 must be counted, .0001 must not.
mkdir -p "$T/state2" "$T/data2"
cat > "$T/ct2" <<'EOF'
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.50 dst=1.1.1.1 sport=2001 dport=443 packets=1 bytes=100 tos=0 src=1.1.1.1 dst=192.168.2.50 sport=443 dport=2001 packets=1 bytes=1000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv4 2 tcp 6 119 ESTABLISHED src=192.168.2.1 dst=2.2.2.2 sport=2002 dport=443 packets=1 bytes=200 tos=0 src=2.2.2.2 dst=192.168.2.1 sport=443 dport=2002 packets=1 bytes=2000 tos=0 [ASSURED] mark=0 zone=0 use=2
ipv6 2 tcp 6 119 ESTABLISHED src=fdc8:64ed:f962:0000:0000:0000:0000:0001 dst=2400:3200:0000:0000:0000:0000:0000:0001 sport=2003 dport=443 packets=1 bytes=300 tos=0 src=2400:3200:0000:0000:0000:0000:0000:0001 dst=fdc8:64ed:f962:0000:0000:0000:0000:0001 sport=443 dport=2003 packets=1 bytes=3000 tos=0 [ASSURED] mark=0 use=1
ipv6 2 tcp 6 119 ESTABLISHED src=fdc8:64ed:f962:0000:0000:0000:0000:0050 dst=2400:3200:0000:0000:0000:0000:0000:0002 sport=2004 dport=443 packets=1 bytes=400 tos=0 src=2400:3200:0000:0000:0000:0000:0000:0002 dst=fdc8:64ed:f962:0000:0000:0000:0000:0050 sport=443 dport=2004 packets=1 bytes=4000 tos=0 [ASSURED] mark=0 use=1
EOF
# The isolated PATH has no ip. This positive case needs a successful
# empty neighbour dump. lan6-selftest covers failed and partial dumps.
mkdir -p "$T/empty-neigh"
printf '%s\n' '#!/bin/sh' '[ "$*" = "-6 neigh show" ]' > "$T/empty-neigh/ip"
chmod +x "$T/empty-neigh/ip"
run_collector_at 30 "$T/state2" "$T/data2" "$T/ct2" /nonexistent "PATH=$T/empty-neigh:$PATH" \
    TRAFFIC_SELF="192.168.2.1 fdc8:64ed:f962:0000:0000:0000:0000:0001" \
    TRAFFIC_LAN6=fdc8:64ed:f962:
c2() { awk -F'\t' -v ip="$1" '$1==ip {print $2}' "$T/state2/clients.tsv"; }
chk "20 路由器自身 v4 地址不计入客户端"     ""                  "$(c2 '192.168.2.1')"
chk "20a 路由器自身 v6 地址不计入客户端"    ""                  "$(c2 'fdc8:64ed:f962:0000:0000:0000:0000:0001')"
chk "20b v6 客户端仍被统计"                 "4400"              "$(c2 'fdc8:64ed:f962:0000:0000:0000:0000:0050')"
chk "20c v4 客户端仍被统计"                 "1100"              "$(c2 '192.168.2.50')"
chk "20d 客户端恰好两台"                    "2"                 "$(grep -c . "$T/state2/clients.tsv")"
chk "20e 自身流量归入 router 而非客户端"    "5500"              "$(cat "$T/state2/router.tsv")"
chk "20f 快照不把自身地址列为客户端"        "0"                 "$(grep -o '"ip":"192.168.2.1"' "$T/state2/summary.json" 2>/dev/null | wc -l | tr -d ' ')"
chk "20g 快照报告自身地址（页面可见）"      "192.168.2.1 fdc8:64ed:f962:0000:0000:0000:0000:0001" \
    "$(grep -o '"self":"[^"]*"' "$T/state2/summary.json" 2>/dev/null | cut -d'"' -f4)"

echo
echo "=== 状态版本变更后重建存量计数器 ==="
# /tmp/traffic survives an upgrade, so the row that used to be the box's own
# address is already in clients.tsv - and a running total is only ever added to,
# so it would sit at the top of the client list forever.  An older schema forces
# a rebuild; the same schema must not, or every restart would wipe the counters.
mkdir -p "$T/state3" "$T/data3"
printf '192.168.2.1\t39587169\n' > "$T/state3/clients.tsv"
printf '999\n' > "$T/state3/version"
run_collector_at 30 "$T/state3" "$T/data3" "$T/ct" "$T/ql"
c3() { awk -F'\t' -v ip="$1" '$1==ip {print $2}' "$T/state3/clients.tsv"; }
chk "21 旧版本的存量客户端行被清除"         ""                  "$(c3 '192.168.2.1')"
chk "21a 新版本号已写入"                    "$SCHEMA"                 "$(sed -n '1p' "$T/state3/version")"
chk "21b 计数器是从新数据重建的"            "72600"             "$(c3 '192.168.2.138')"
# second run: the schema now matches, so the totals must survive it untouched
run_collector_at 30 "$T/state3" "$T/data3" "$T/ct" "$T/ql"
chk "21c 版本未变时不会清空计数器"          "72600"             "$(c3 '192.168.2.138')"

echo
echo "=== 自动探测路由器自身地址（设备实走路径）==="
# Nobody sets 'self' by hand: on the router the collector finds the addresses
# itself, which is the path the field report came from and the one that has to
# keep working.  A stub 'ip' stands in for the LAN interface, link-local
# address included, because 'ip -6 addr show' prints one.
mkdir -p "$T/fakebin" "$T/state4" "$T/data4"
cat > "$T/fakebin/ip" <<'EOF'
#!/bin/sh
case "$*" in
    "-4 addr show dev br-lan")
        printf '    inet 192.168.2.1/24 brd 192.168.2.255 scope global br-lan\n' ;;
    "-6 addr show dev br-lan")
        printf '    inet6 fdc8:64ed:f962::1/64 scope global\n'
        printf '    inet6 fe80::1/64 scope link\n' ;;
esac
EOF
chmod +x "$T/fakebin/ip"
# no TRAFFIC_SELF and no TRAFFIC_LAN6: both are detected through the stub
run_collector_at 30 "$T/state4" "$T/data4" "$T/ct2" /nonexistent "PATH=$T/fakebin:$PATH"
c4() { awk -F'\t' -v ip="$1" '$1==ip {print $2}' "$T/state4/clients.tsv"; }
chk "22 自动探测到 LAN 地址并排除"          ""                  "$(c4 '192.168.2.1')"
chk "22a 自动探测到 v6 地址并排除"          ""                  "$(c4 'fdc8:64ed:f962:0000:0000:0000:0000:0001')"
chk "22b v6 客户端不受影响"                 "4400"              "$(c4 'fdc8:64ed:f962:0000:0000:0000:0000:0050')"
chk "22c 探到的地址写入快照（v4+v6，v6 已展开）" \
    "192.168.2.1 fdc8:64ed:f962:0000:0000:0000:0000:0001 fe80:0000:0000:0000:0000:0000:0000:0001" \
    "$(grep -o '"self":"[^"]*"' "$T/state4/summary.json" 2>/dev/null | cut -d'"' -f4)"
chk "22d 自动探测时自身流量仍归 router"     "5500"              "$(cat "$T/state4/router.tsv")"

echo
echo "=== 逐客户端字节计数（nft）==="
# The counters are what makes the client totals independent of the conntrack
# table.  A stub nft stands in for the kernel: it remembers which chains and
# rules were added and prints the byte counters the test sets, so rule building,
# reading, the delta and the rebuild after a firewall reload are all exercised
# offline.
mkdir -p "$T/fakebin" "$T/nft5" "$T/state5" "$T/data5"
cat > "$T/fakebin/nft" <<'EOF'
#!/bin/sh
# The table is always "<family> traffic_acct", so the chain name is the fifth
# argument for every call shape the collector uses.
S=${NFTS:?}
mkdir -p "$S"
case "$1" in
    add)
        case "$2" in
            table) : ;;
            chain) : > "$S/rules.$5" ;;
            rule)
                ch="$5"; shift 5
                printf '%s\n' "$*" >> "$S/rules.$ch" ;;
        esac ;;
    flush)
        [ "$2" = chain ] && : > "$S/rules.$5" ;;
    list)
        ch="$5"
        [ -f "$S/rules.$ch" ] || exit 1
        printf 'table inet traffic_acct {\n\tchain %s {\n' "$ch"
        while read -r line; do
            [ -n "$line" ] || continue
            a=$(printf '%s\n' "$line" | awk '{ for (i = 1; i <= NF; i++) if ($i == "saddr" || $i == "daddr") print $(i + 1) }')
            b=$(awk -v a="$a" '$1 == a { print $2 }' "$S/counters.$ch" 2>/dev/null)
            [ -n "$b" ] || b=0
            printf '\t\t%s counter packets 1 bytes %s\n' "$line" "$b"
        done < "$S/rules.$ch"
        printf '\t}\n}\n' ;;
esac
exit 0
EOF
chmod +x "$T/fakebin/nft"
# Windows ships a `timeout` that waits for a key rather than running a
# command, and on this machine /c/WINDOWS/system32 comes first in PATH, so
# `command -v timeout` resolved to it.  collector.sh's nft_run() then ran
# `timeout 5 nft ...`, nft never executed, and the whole counter layer
# degraded silently: "acct":0 and no rules.pre.  BusyBox and coreutils both
# provide timeout, so this is a property of the test machine, not of the
# package - the suite supplies the POSIX contract it assumed.  It enforces a
# real bound rather than exec'ing blindly, so a wedged command still ends.
cat > "$T/fakebin/timeout" <<'EOF'
#!/bin/sh
set -u
secs="$1"; shift
"$@" &
cmd=$!
( sleep "$secs"; kill -9 "$cmd" 2>/dev/null ) &
killer=$!
wait "$cmd"; rc=$?
kill "$killer" 2>/dev/null
exit "$rc"
EOF
chmod +x "$T/fakebin/timeout"
# one live host, one more live host, and a stale arp entry that is not a client
cat > "$T/arp5" <<'EOF'
IP address       HW type     Flags       HW address            Mask     Device
192.168.2.50     0x1         0x2         aa:bb:cc:dd:ee:01     *        br-lan
192.168.2.51     0x1         0x2         aa:bb:cc:dd:ee:02     *        br-lan
192.168.2.99     0x1         0x0         00:00:00:00:00:00     *        br-lan
192.168.1.7      0x1         0x2         aa:bb:cc:dd:ee:03     *        br-lan
EOF
printf '192.168.2.50 1000\n192.168.2.51 0\n' > "$T/nft5/counters.pre"
printf '192.168.2.50 10000\n192.168.2.51 0\n' > "$T/nft5/counters.post"
run_collector_at 30 "$T/state5" "$T/data5" "$T/ct2" /nonexistent \
    "PATH=$T/fakebin:$PATH" "NFTS=$T/nft5" "TRAFFIC_ARPFILE=$T/arp5" \
    TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
chk "23 只给真正的 LAN 邻居建计数规则"      "2"                 "$(grep -c 'saddr' "$T/nft5/rules.pre" 2>/dev/null)"
chk "23a 陈旧的 arp 表项不建规则"           "0"                 "$(grep -c '192.168.2.99' "$T/nft5/rules.pre" 2>/dev/null)"
chk "23b WAN 网段邻居不建规则"              "0"                 "$(grep -c '192.168.1.7' "$T/nft5/rules.pre" 2>/dev/null)"
# The cumulative per-client file is asserted rather than the per-round delta:
# the collector primes its baseline at startup, so by the time the runner has
# seen a completed round the delta of that first reading is already accounted
# and the delta file shows the (zero) change of the round itself.
chk "23c 下行按目的地址计（postrouting）"   "10000"             "$(awk -F'\t' '$1=="192.168.2.50"{print $2}' "$T/state5/acct.tsv")"
chk "23d 上行按源地址计（prerouting）"      "1000"              "$(awk -F'\t' '$1=="192.168.2.50"{print $3}' "$T/state5/acct.tsv")"
chk "23e 客户端总量来自计数器"              "11000"             "$(awk -F'\t' '$1=="192.168.2.50"{print $2}' "$T/state5/clients.tsv")"
chk "23f 快照报告计数层已启用"              "1"                 "$(grep -o '"acct":[0-9]*' "$T/state5/summary.json" | cut -d: -f2)"
# The Makefile substitutes the package version in at build time; here it is the
# unsubstituted placeholder, and that it is present at all is what matters: the
# page shows it so an installed fix can be told from one that is not running.
chk "23f2 快照报告采集器版本"               "dev"               "$(grep -o '"version":"[^"]*"' "$T/state5/summary.json" | cut -d'"' -f4)"
# client_bytes is the page's per-client denominator.  It is produced by its
# own awk over clients.tsv (column 2), separate from the top-clients array,
# so it is asserted against a sum this test computes itself: a change of
# file or of column in that awk now fails here instead of passing quietly.
# The reader must be totf: "accounted" carries only the nft counters' down/up,
# so asking acctf for client_bytes returns an empty string on every snapshot
# and the mismatch would read as a product bug rather than a lookup mistake.
totf() { grep -o '"totals":{[^}]*}' "$1" | sed -n "s/.*\"$2\":\([0-9]*\).*/\1/p"; }
chk "23f3 client_bytes 等于客户端字节之和"  "$(awk -F'\t' '{s+=$2} END{print s+0}' "$T/state5/clients.tsv")" \
                                            "$(totf "$T/state5/summary.json" client_bytes)"
# 23f3 can only tell column 2 from column 3 if the fixture makes them
# differ.  Without this guard, a fixture whose columns happen to be equal
# would let a wrong-column awk pass - the vacuous case to avoid.
chk "23f4 夹具可辨别列 2 与列 3"            "different" \
    "$( [ "$(awk -F'\t' '{s+=$2} END{print s+0}' "$T/state5/clients.tsv")" != "$(awk -F'\t' '{s+=$3} END{print s+0}' "$T/state5/clients.tsv")" ] && echo different || echo same )"
acctf() { grep -o '"accounted":{[^}]*}' "$1" | sed -n "s/.*\"$2\":\([0-9]*\).*/\1/p"; }
chk "23g 快照报告计数器总量（下行）"        "10000"             "$(acctf "$T/state5/summary.json" down)"
chk "23g2 快照报告计数器总量（上行）"       "1000"              "$(acctf "$T/state5/summary.json" up)"
# Large byte counters must survive every TSV and JSON serialization step.
# A 32-bit awk printf %d clamps them to 2147483647 on the router.
mkdir -p "$T/large"
: > "$T/large/flow.state"
: > "$T/large/dnsmap.tsv"
printf 'Large App\t1000000000\t3000000000\nOther\t0\t0\n' > "$T/large/totals.tsv"
printf '192.168.2.50\t4000000000\n192.168.2.51\t1000000000\n' > "$T/large/clients.tsv"
printf 'Large App\t192.168.2.50\t3000000000\n' > "$T/large/ac.tsv"
printf '0\t0\t0\t0\n' > "$T/large/stat.tsv"
printf '0\n0\n' > "$T/large/wan.tsv"
sed '$d' "$COLLECTOR" > "$T/collector-functions.sh"
(
    . "$T/collector-functions.sh"
    STATE_DIR="$T/large"
    WAN_IF=
    ACCT_ON=0
    CFG_TOP_APPS=10
    CFG_TOP_CLIENTS=10
    TRAFFIC_LEASES=/nonexistent
    write_summary
)
chk "23g3 大流量应用下行不截断" "3000000000" "$(grep -o '"name":"Large App","down":[0-9]*' "$T/large/summary.json" | cut -d: -f3)"
chk "23g4 大流量应用上行不截断" "1000000000" "$(grep -o '"name":"Large App"[^}]*"up":[0-9]*' "$T/large/summary.json" | sed -n 's/.*"up":\([0-9]*\).*/\1/p')"
chk "23g5 大流量应用主客户端不截断" "3000000000" "$(grep -o '"name":"Large App"[^}]*"top_bytes":[0-9]*' "$T/large/summary.json" | sed -n 's/.*"top_bytes":\([0-9]*\).*/\1/p')"
chk "23g6 大流量客户端不截断" "4000000000" "$(grep -o '"ip":"192.168.2.50"[^}]*"bytes":[0-9]*' "$T/large/summary.json" | sed -n 's/.*"bytes":\([0-9]*\).*/\1/p')"
chk "23g7 汇总下行不截断" "3000000000" "$(totf "$T/large/summary.json" down)"
chk "23g8 客户端总和不截断" "5000000000" "$(totf "$T/large/summary.json" client_bytes)"
# second round: only the increase is added, not the absolute counter again
printf '192.168.2.50 3000\n192.168.2.51 0\n' > "$T/nft5/counters.pre"
printf '192.168.2.50 25000\n192.168.2.51 0\n' > "$T/nft5/counters.post"
run_collector_at 30 "$T/state5" "$T/data5" "$T/ct2" /nonexistent \
    "PATH=$T/fakebin:$PATH" "NFTS=$T/nft5" "TRAFFIC_ARPFILE=$T/arp5" \
    TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
chk "23h 增量累加而不是重复计入绝对值"      "3000"              "$(awk -F'\t' '$1=="192.168.2.50"{print $3}' "$T/state5/acct.tsv")"
# A new client must not reset the counters that are already running: flushing
# and rebuilding the rule set on any neighbour change would throw away the
# traffic of the interval the rebuild happened in, and neighbour entries expire
# and come back all the time.
cat >> "$T/arp5" <<'EOF'
192.168.2.52     0x1         0x2         aa:bb:cc:dd:ee:04     *        br-lan
EOF
printf '192.168.2.50 13000\n192.168.2.51 0\n192.168.2.52 700\n' > "$T/nft5/counters.pre"
printf '192.168.2.50 35000\n192.168.2.51 0\n192.168.2.52 900\n' > "$T/nft5/counters.post"
run_collector_at 30 "$T/state5" "$T/data5" "$T/ct2" /nonexistent \
    "PATH=$T/fakebin:$PATH" "NFTS=$T/nft5" "TRAFFIC_ARPFILE=$T/arp5" \
    TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
chk "23h2 新增客户端不重置已有计数器"       "13000"             "$(awk -F'\t' '$1=="192.168.2.50"{print $3}' "$T/state5/acct.tsv")"
chk "23h3 新增客户端立刻开始计数"           "700"               "$(awk -F'\t' '$1=="192.168.2.52"{print $3}' "$T/state5/acct.tsv")"
chk "23h4 新客户端也建了规则"               "3"                 "$(grep -c 'saddr' "$T/nft5/rules.pre" 2>/dev/null)"
# a firewall reload flushes the whole ruleset, ours included: the chains have to
# come back, and the counters restart from a lower value
rm -f "$T/nft5/rules.pre" "$T/nft5/rules.post"
printf '192.168.2.50 200\n192.168.2.51 0\n' > "$T/nft5/counters.pre"
printf '192.168.2.50 500\n192.168.2.51 0\n' > "$T/nft5/counters.post"
run_collector_at 30 "$T/state5" "$T/data5" "$T/ct2" /nonexistent \
    "PATH=$T/fakebin:$PATH" "NFTS=$T/nft5" "TRAFFIC_ARPFILE=$T/arp5" \
    TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
chk "23i 防火墙重载后计数规则自愈"          "3"                 "$(grep -c 'saddr' "$T/nft5/rules.pre" 2>/dev/null)"
chk "23j 计数器归零后按新绝对值计增量"      "35500"             "$(awk -F'\t' '$1=="192.168.2.50"{print $2}' "$T/state5/acct.tsv")"
chk "23k 累计值在之前各轮基础上继续"        "13200"             "$(awk -F'\t' '$1=="192.168.2.50"{print $3}' "$T/state5/acct.tsv")"
# without nft the client totals fall back to conntrack, and the snapshot says so
run_collector_at 30 "$T/state6" "$T/data6" "$T/ct" "$T/ql" TRAFFIC_SELF="192.168.2.1"
chk "23l 无 nft 时降级并如实上报"           "0"                 "$(grep -o '"acct":[0-9]*' "$T/state6/summary.json" | cut -d: -f2)"
chk "23m 降级原因写入快照"                  "nft is not installed" "$(grep -o '"acct_error":"[^"]*"' "$T/state6/summary.json" | cut -d'"' -f4)"
chk "23n 降级时客户端总量仍由 conntrack 给出" "72600"           "$(awk -F'\t' '$1=="192.168.2.138"{print $2}' "$T/state6/clients.tsv")"

# Also reproduce a runner with nft installed but without firewall access.
printf '%s\n' '#!/bin/sh' 'exit 1' > "$T/blocked/nft"
chmod +x "$T/blocked/nft"
run_collector_at 30 "$T/state-denied" "$T/data-denied" "$T/ct" "$T/ql" \
    "PATH=$T/blocked:$PATH" TRAFFIC_SELF="192.168.2.1"
chk "23o nft 缺权限时说明建表失败" "the counter table could not be set up" \
    "$(grep -o '"acct_error":"[^"]*"' "$T/state-denied/summary.json" | cut -d'"' -f4)"
chk "23p 建表失败仍由 conntrack 计量" "72600" \
    "$(awk -F'\t' '$1=="192.168.2.138"{print $2}' "$T/state-denied/clients.tsv")"

echo
echo "=== 快照结构（页面读取的字段必须在这一层）==="
# A field written into the wrong nesting level is invisible: rpcd only checks
# that the file starts with a brace, and the page simply reads undefined.  The
# whole status strip lost its rows that way once, so the shape is asserted
# rather than assumed.  awk is used so the suite keeps working without node.
shape() {
    # top-level keys only: strip everything inside the nested objects/arrays
    sed -e 's/,"apps":\[.*$//' -e 's/^[^{]*{//' "$1" \
        | tr ',' '\n' | sed -n 's/^"\([a-z_]*\)":.*/\1/p'
}
chk "25 快照是合法 JSON（首字符）"          "{"                 "$(head -c 1 "$T/state5/summary.json")"
chk "25a 元数据在顶层：version"             "version"           "$(shape "$T/state5/summary.json" | grep -x version)"
chk "25b 元数据在顶层：acct"                "acct"              "$(shape "$T/state5/summary.json" | grep -x acct)"
chk "25c 元数据在顶层：self"                "self"              "$(shape "$T/state5/summary.json" | grep -x self)"
chk "25d 元数据在顶层：pending"             "pending"           "$(shape "$T/state5/summary.json" | grep -x pending)"
chk "25e 总量仍在 totals 内"                "1"                 "$(grep -c '"totals":{"down"' "$T/state5/summary.json")"
chk "25f 元数据没有混进 totals"             "0"                 "$(sed -n 's/.*"totals":{\([^}]*\)}.*/\1/p' "$T/state5/summary.json" | grep -c '"version"')"
# a snapshot that does not parse is worse than one that is empty, and node is
# not available on the target, so balance is checked the cheap way
chk "25g 引号成对（偶数个双引号）"          "0"                 "$(( $(tr -cd '"' < "$T/state5/summary.json" | wc -c) % 2 ))"
# A snapshot written before the first round means "no snapshot" can only mean
# the service is not running; without it, a collector stuck in round one looks
# exactly like one that never started.
chk "25h 轮次计数器在快照里"                "1"                 "$(grep -c '"rounds":[0-9]' "$T/state5/summary.json")"
mkdir -p "$T/state8" "$T/data8" "$T/start-bin"
# Capture the bootstrap snapshot at the first conntrack scan. A fast first
# round can otherwise replace it between two checks by the test process.
cat > "$T/start-bin/awk" <<'EOF'
#!/bin/sh
case " $* " in
  *'/connections.awk '*) [ -e "$STATE_DIR/startup.json" ] || cp "$STATE_DIR/summary.json" "$STATE_DIR/startup.json" ;;
esac
exec "$START_AWK" "$@"
EOF
chmod +x "$T/start-bin/awk"
( START_AWK="$(command -v awk)" PATH="$T/start-bin:$PATH" UCI=/bin/true CT="$T/ct" TRAFFIC_QUERYLOG="$T/ql" TRAFFIC_LAN4=192.168.2. \
  TRAFFIC_INTERVAL=30 TRAFFIC_DATADIR="$T/data8" TRAFFIC_APPMAP="$T/apps.tsv" \
  TRAFFIC_CATEGORIES="$T/categories.tsv" STATE_DIR="$T/state8" \
  SELF_DIR="$(cd "$SELF/../root/usr/share/traffic" && pwd)" \
  sh "$COLLECTOR" >/dev/null 2>&1 ) &
stpid=$!
i=0
while [ "$i" -lt 40 ]; do
  [ -s "$T/state8/startup.json" ] && break
  sleep 0.2; i=$((i + 1))
done
chk "25i 启动即写出快照（第一轮之前）"      "0"                 "$(rounds_at "$T/state8/startup.json")"
chk "25j 启动快照已带版本与自身地址"        "yes"               "$(grep -q '"version":"' "$T/state8/startup.json" && grep -q '"self":"' "$T/state8/startup.json" && echo yes || echo no)"
kill $stpid 2>/dev/null; wait $stpid 2>/dev/null

echo
echo "=== dnsmasq 查询日志作为第二域名来源 ==="
# On a router where passwall has taken dnsmasq over, the proxied domains are
# answered by passwall and never reach AdGuard Home, and the queries AdGuard
# does see arrive from dnsmasq instead of from the device.  dnsmasq's own log has
# both the device address and those domains.
mkdir -p "$T/state7" "$T/data7"
: > "$T/dnsmasq.log"
run_collector_at 30 "$T/state7" "$T/data7" "$T/ct2" /nonexistent \
    "TRAFFIC_DNSLOG=$T/dnsmasq.log" TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
cat >> "$T/dnsmasq.log" <<'EOF'
Aug 10 12:00:00 router daemon.info dnsmasq[1234]: query[A] www.youtube.com from 192.168.2.50
Aug 10 12:00:00 router daemon.info dnsmasq[1234]: reply www.youtube.com is 142.250.185.78
Aug 10 12:00:01 router daemon.info dnsmasq[1234]: query[AAAA] www.youtube.com from 192.168.2.50
Aug 10 12:00:01 router daemon.info dnsmasq[1234]: reply www.youtube.com is <CNAME>
Aug 10 12:00:02 router daemon.info dnsmasq[1234]: query[A] cdn.example.net from 192.168.2.51
Aug 10 12:00:02 router daemon.info dnsmasq[1234]: forwarded cdn.example.net to 127.0.0.1
Aug 10 12:00:03 router daemon.info dnsmasq[1234]: cached cdn.example.net is 203.0.113.9
Aug 10 12:00:04 router daemon.info dnsmasq[1234]: query[A] bad.example.org from 192.168.2.50
Aug 10 12:00:04 router daemon.info dnsmasq[1234]: reply bad.example.org is NODATA
EOF
run_collector_at 30 "$T/state7" "$T/data7" "$T/ct2" /nonexistent \
    "TRAFFIC_DNSLOG=$T/dnsmasq.log" TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
d7() { awk -F'\t' -v d="$1" '$2==d {print $1" "$3}' "$T/state7/dnsmap.tsv"; }
chk "24 从 dnsmasq 日志取得客户端与域名"    "192.168.2.50 142.250.185.78" "$(d7 'www.youtube.com')"
chk "24a cached 行同样算作应答"             "192.168.2.51 203.0.113.9"   "$(d7 'cdn.example.net')"
chk "24b CNAME 行不算地址"                  "0"                 "$(grep -c 'CNAME' "$T/state7/dnsmap.tsv" 2>/dev/null)"
chk "24c NODATA 行不算地址"                 "0"                 "$(grep -c 'NODATA' "$T/state7/dnsmap.tsv" 2>/dev/null)"
chk "24d forwarded 行（上游地址）不算应答"  "0"                 "$(grep -c '	127.0.0.1$' "$T/state7/dnsmap.tsv" 2>/dev/null)"
chk "24e 域名已归一化为小写"                "192.168.2.50 142.250.185.78" "$(d7 'www.youtube.com')"
# incremental: only what is new is read, so a repeated run must not duplicate
before=$(grep -c . "$T/state7/dnsmap.tsv")
cat >> "$T/dnsmasq.log" <<'EOF'
Aug 10 12:00:09 router daemon.info dnsmasq[1234]: query[A] news.example.com from 192.168.2.51
Aug 10 12:00:09 router daemon.info dnsmasq[1234]: reply news.example.com is 198.51.100.7
EOF
run_collector_at 30 "$T/state7" "$T/data7" "$T/ct2" /nonexistent \
    "TRAFFIC_DNSLOG=$T/dnsmasq.log" TRAFFIC_SELF="192.168.2.1" TRAFFIC_LAN6=fdc8:64ed:f962:
chk "24f 只读取新增部分"                    "$((before + 1))"  "$(grep -c . "$T/state7/dnsmap.tsv")"
chk "24g 新增段的域名也拿到了"              "192.168.2.51 198.51.100.7" "$(d7 'news.example.com')"

echo
echo "=== 整点滚动：hourly.tsv 与 series1h.tsv ==="
# roll_hour is the only writer of both files, and it runs when the hour string
# changes - which a test cannot wait for.  A date stub that serves the hour from
# a file makes the rollover happen on demand while every other date call (the
# epoch a sample is stamped with) still goes to the real clock.
REALDATE=$(command -v date)
mkdir -p "$T/bin" "$T/state9" "$T/data9"
printf '%s\n' "$SCHEMA" > "$T/state9/version"   # matching schema, so what is seeded stays
printf 'YouTube\t1000\t5000\n' > "$T/state9/totals.tsv"   # name, up, down
printf '192.168.2.99\t6000\n'  > "$T/state9/clients.tsv"
printf '777\n'                 > "$T/state9/router.tsv"
# The device counters for this phase, and the device itself.  roll_hour now
# archives the WAN counters as its own kind of row, so this phase has to have a
# device: without one iface_account writes nothing and the archived device row
# would be missing for a reason that has nothing to do with the code under test.
# The counters never move, so every round contributes a delta of zero and the
# one hour this phase archives carries exactly the seeded session total.
printf '4000\n900\n'           > "$T/state9/wan.tsv"
cat > "$T/netdev9" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:    1000       10    0    0    0     0          0         0     1000       10    0    0    0     0       0          0
  eth2: 5000000     4000    0    0    0     0          0         0   800000     3000    0    0    0     0       0          0
EOF
printf 'Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n' > "$T/route9"
printf 'eth2\t00000000\t0102A8C1\t0003\t0\t0\t0\t00000000\t0\t0\t0\n' >> "$T/route9"
printf 'h0\n' > "$T/fakehour"
cat > "$T/bin/date" <<EOF
#!/bin/sh
case "\$1" in
    +%Y-%m-%dT%H) cat "$T/fakehour" 2>/dev/null ;;
    *) exec "$REALDATE" "\$@" ;;
esac
EOF
chmod +x "$T/bin/date"
: > "$T/ctempty"

wait_rounds() {
    local st="$1" want="$2" i=0 at
    while [ "$i" -lt 150 ]; do
        at=$(rounds_at "$st/summary.json")
        case "$at" in ''|*[!0-9]*) at=0 ;; esac
        [ "$at" -ge "$want" ] && return 0
        sleep 0.2
        i=$((i + 1))
    done
    return 1
}

# env, not a bare assignment prefix: this shell does not treat a quoted
# "NAME=value" word as an assignment, so the prefix form only works unquoted -
# and the device paths have to be quoted because they are built from $T.
env PATH="$T/bin:$PATH" UCI=/bin/true CT="$T/ctempty" \
  TRAFFIC_QUERYLOG=/nonexistent TRAFFIC_LAN4=192.168.2. TRAFFIC_INTERVAL=2 \
  TRAFFIC_DATADIR="$T/data9" TRAFFIC_APPMAP="$T/apps.tsv" \
  TRAFFIC_CATEGORIES="$T/categories.tsv" STATE_DIR="$T/state9" \
  "TRAFFIC_PROC_NET_DEV=$T/netdev9" "TRAFFIC_PROC_NET_ROUTE=$T/route9" \
  TRAFFIC_PROC_NET_ROUTE6=/nonexistent \
  SELF_DIR="$(cd "$SELF/../root/usr/share/traffic" && pwd)" \
  sh "$COLLECTOR" >/dev/null 2>&1 &
hpid=$!
# One round in the old hour, then turn the clock over and let it roll once.
wait_rounds "$T/state9" 1
printf 'h1\n' > "$T/fakehour"
wait_rounds "$T/state9" 3
# A second rollover with no traffic in between.  The history has to gain its
# point but not a second copy of the bytes the first roll already archived, and
# the live counters have to survive it untouched - that difference is the whole
# point of snapshotting and differencing instead of resetting.
printf 'h2\n' > "$T/fakehour"
wait_rounds "$T/state9" 5
kill "$hpid" 2>/dev/null
wait "$hpid" 2>/dev/null
sleep 0.3

h9="$T/data9/hourly.tsv"
# The archived row is <hour>\t<kind>\t<name>\t<down>\t<up>, which is the layout the
# backend reads.  Seeded asymmetrically on purpose: equal numbers would hide a
# swap, and a swap is exactly what this asserts against.
chk "26 整点应用行下/上未错位"              "5000/1000" "$(awk -F'\t' '$2=="app"    && $3=="YouTube" { printf "%s/%s", $4, $5 }' "$h9")"
chk "26a 整点客户端行记字节数"              "6000/0"    "$(awk -F'\t' '$2=="client" { printf "%s/%s", $4, $5 }' "$h9")"
chk "26b 整点隧道行记路由器自身流量"        "777"       "$(awk -F'\t' '$2=="router" { printf "%s", $4 }' "$h9")"
chk "26c 整点只归档一次"                    "1"         "$(awk -F'\t' '$2=="router"' "$h9" | wc -l | tr -d ' ')"
chk "26d 归档行数 = 四类各一行"             "4"         "$(grep -c . "$h9")"
# The device counters of the hour, as a fourth kind of row.  The archive's app
# rows are the attribution, which under flow offloading is a small fraction of
# what the box carried - so a range view totals from this row instead, and it has
# to be the seed and not the attribution.  Seeded asymmetrically again, and the
# app row above is 5000/1000, so a row that had been filled from the attribution
# would fail this even if the columns were right.
chk "26d1 整点网卡行记设备字节"             "4000/900"  "$(awk -F'\t' '$2=="wan" { printf "%s/%s", $4, $5 }' "$h9")"
chk "26d2 网卡行带 wan 类型与占位名"        "wan/-"     "$(awk -F'\t' '$2=="wan" { printf "%s/%s", $2, $3 }' "$h9")"
chk "26d3 网卡行归到被滚动的小时"           "1"         "$(awk -F'\t' '$1=="h1" && $2=="wan"' "$h9" | wc -l | tr -d ' ')"
# The row is a total and not an application.  A writer that emitted it as an app
# row instead would put a "-" entry in the application table of every range view.
chk "26d4 网卡行不冒充应用行"               "0"         "$(awk -F'\t' '$2=="app" && $3=="-"' "$h9" | wc -l | tr -d ' ')"
chk "26d5 网卡会话累计未被归档清空"         "4000/900"  "$(sed -n '1p' "$T/state9/wan.tsv")/$(sed -n '2p' "$T/state9/wan.tsv")"
# The device baseline the next delta is measured against.  It is advanced by the
# roll, and it is what makes the second roll below archiving nothing rather than
# the same bytes twice.
chk "26d6 整点推进了网卡快照"               "4000/900"  "$(sed -n '1p' "$T/state9/arch/wan.snap")/$(sed -n '2p' "$T/state9/arch/wan.snap")"
# The 7-day series uses WAN deltas even when attribution differs.
chk "26e series1h 下行取网卡增量"            "4000"      "$(cut -f2 "$T/data9/series1h.tsv" | head -n 1)"
chk "26f series1h 上行取网卡增量"            "900"       "$(cut -f3 "$T/data9/series1h.tsv" | head -n 1)"
chk "26g series1h 每次滚动一个点"           "2"         "$(grep -c . "$T/data9/series1h.tsv")"
chk "26h series1h 无流量的小时为 0"         "0/0"       "$(sed -n '2p' "$T/data9/series1h.tsv" | cut -f2,3 | tr '\t' '/')"
# The second roll had nothing new to archive, and the live counters it measured
# against are still there: zeroing them here is what used to make the page lose
# the session's traffic at the top of every hour.
chk "26i 第二次滚动不重复归档"              "4"         "$(grep -c . "$h9")"
# The device row has to obey the same rule as the router row: the second roll
# archived nothing, so the hour it ran in must not gain a copy of the bytes the
# first roll already recorded.  This is the assertion the snapshot exists for.
chk "26i1 第二次滚动不重复归档网卡行"       "1"         "$(awk -F'\t' '$2=="wan"' "$h9" | wc -l | tr -d ' ')"
chk "26i2 第二次滚动的小时没有网卡行"       "0"         "$(awk -F'\t' '$1=="h2" && $2=="wan"' "$h9" | wc -l | tr -d ' ')"
chk "26i3 第二次滚动后快照仍是原值"         "4000/900"  "$(sed -n '1p' "$T/state9/arch/wan.snap")/$(sed -n '2p' "$T/state9/arch/wan.snap")"
chk "26j 整点不再清空应用累计"              "5000"      "$(awk -F'\t' '$1=="YouTube"{print $3}' "$T/state9/totals.tsv")"
chk "26k 整点不再清空路由器累计"            "777"       "$(sed -n '1p' "$T/state9/router.tsv")"
# The hour in progress, in device counters, for the backend to publish on the
# bucket it appends.  After the roll the session total and the snapshot are the
# same, so the current hour starts at zero rather than repeating the archived
# hour; a collector that published the session cumulative here instead would
# double every hour of every range once the hour turned over.
chk "26l 进行中的小时发布网卡增量"          "0/0"       "$(sed -n '1p' "$T/state9/cur.iface")/$(sed -n '2p' "$T/state9/cur.iface")"
chk "26m 网卡增量取自快照之差而非会话累计"  "no" \
    "$([ "$(sed -n '1p' "$T/state9/cur.iface")" = "4000" ] && echo yes || echo no)"


echo
echo "=== WAN 接口计数器：权威总量与曲线 ==="
# Under flow offloading the attribution layer only sees a fraction of what the
# box carried - measured on the router, conntrack recorded 147 MiB while the WAN
# device carried 2579 MiB, 5.7% - so the totals, the series and the peak are
# taken from the WAN device's own counters instead.  Both the routing table that
# names the device and /proc/net/dev itself are overridable, which is what lets
# this run without a router.  eth2 carries rx=5000000, tx=800000.
#
# Every phase here is deterministic on purpose: the fake device counters never
# change, so a round contributes either the seeded difference or nothing at all,
# and the assertions hold however many rounds the collector manages to finish
# before it is stopped.
mkdir -p "$T/state10" "$T/data10" "$T/state11" "$T/data11" \
         "$T/state12" "$T/data12" "$T/state13" "$T/data13"
cat > "$T/netdev" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:    1000       10    0    0    0     0          0         0     1000       10    0    0    0     0       0          0
  eth2: 5000000     4000    0    0    0     0          0         0   800000     3000    0    0    0     0       0          0
EOF
: > "$T/netdev-noif"
printf 'Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n' > "$T/route"
printf 'eth2\t00000000\t0102A8C1\t0003\t0\t0\t0\t00000000\t0\t0\t0\n' >> "$T/route"
NETW="TRAFFIC_PROC_NET_DEV=$T/netdev"
RTW="TRAFFIC_PROC_NET_ROUTE=$T/route"
NO6="TRAFFIC_PROC_NET_ROUTE6=/nonexistent"

# No explicit device setting: the default route is what names it, so this covers
# the /proc/net/route parse as well.
run_collector_at 30 "$T/state10" "$T/data10" "$T/ct2" /nonexistent "$NETW" "$RTW" "$NO6"
chk "27  默认路由识别出 WAN 设备"            "eth2" \
    "$(sed -n 's/.*"iface":{"dev":"\([^"]*\)".*/\1/p' "$T/state10/summary.json")"
# The device has counted 5000000 bytes since it came up.  None of that is this
# session's traffic, and a first round that added it would publish a total the
# box never carried in the session being shown.
chk "27a 首次读取只做基线不累加"             "0/0" \
    "$(sed -n 's/.*"iface":{[^}]*"down":\([0-9]*\),"up":\([0-9]*\).*/\1\/\2/p' "$T/state10/summary.json")"
chk "27b 首次读取不写负值"                   "0" "$(grep -c -- '-' "$T/state10/wan.tsv")"

# The curve is the whole point of this fix: it has to be the traffic the box
# carried, because that is what a speed test looks like on the chart.  Its own
# device file is used so the bump below cannot disturb the phases around it, and
# the conntrack file for this phase is empty - so the attributed sample for a
# round is zero, and a series point that is not zero can only have come from the
# interface counters.  The device counters are bumped between two rounds, which
# makes the size of that point exactly the bump: the pass before the first round
# absorbs the starting values as its baseline, and round two is the only round
# that sees the change.
cat > "$T/netdev11" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth2: 5000000     4000    0    0    0     0          0         0   800000     3000    0    0    0     0       0          0
EOF
: > "$T/ctempty11"
env UCI=/bin/true CT="$T/ctempty11" \
  TRAFFIC_QUERYLOG=/nonexistent TRAFFIC_LAN4=192.168.2. TRAFFIC_INTERVAL=2 \
  TRAFFIC_DATADIR="$T/data11" TRAFFIC_APPMAP="$T/apps.tsv" \
  TRAFFIC_CATEGORIES="$T/categories.tsv" STATE_DIR="$T/state11" \
  SELF_DIR="$(cd "$SELF/../root/usr/share/traffic" && pwd)" \
  "TRAFFIC_PROC_NET_DEV=$T/netdev11" "TRAFFIC_PROC_NET_ROUTE=$T/route" \
  TRAFFIC_PROC_NET_ROUTE6=/nonexistent \
  sh "$COLLECTOR" >/dev/null 2>&1 &
i11=$!
wait_rounds "$T/state11" 1
cat > "$T/netdev11" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth2: 5005000     4100    0    0    0     0          0         0   801000     3000    0    0    0     0       0          0
EOF
wait_rounds "$T/state11" 2
kill "$i11" 2>/dev/null
wait "$i11" 2>/dev/null
sleep 0.3
chk "27c 会话总量取自接口计数器的增量"       "5000/1000" \
    "$(sed -n '1p' "$T/state11/wan.tsv")/$(sed -n '2p' "$T/state11/wan.tsv")"
chk "27d 快照总量取自接口计数器"             "5000/1000" \
    "$(sed -n 's/.*"iface":{[^}]*"down":\([0-9]*\),"up":\([0-9]*\).*/\1\/\2/p' "$T/state11/summary.json")"
chk "27e 曲线点取自接口增量而非归属值"       "5000/1000" \
    "$(sed -n '2p' "$T/state11/series10.tsv" | cut -f2,3 | tr '\t' '/')"

# A counter that went backwards means the device was re-created.  Its new reading
# is traffic nothing has accounted for yet; what this guards against is arithmetic
# on unsigned values, which turns a negative difference into an enormous total.
# The version file has to match, or init_state() drops the seeded baseline as
# stale state and the phase would silently test the first-reading path instead.
printf '%s\n' "$SCHEMA" > "$T/state12/version"
printf '9999999\n9999999\n' > "$T/state12/wan.abs"
run_collector_at 30 "$T/state12" "$T/data12" "$T/ct2" /nonexistent "$NETW" "$RTW" "$NO6"
chk "27f 计数回退后按新读数计"               "$(printf '5000000/800000')" \
    "$(sed -n '1p' "$T/state12/wan.tsv")/$(sed -n '2p' "$T/state12/wan.tsv")"
chk "27g 计数回退后没有负值"                 "0" "$(grep -c -- '-' "$T/state12/wan.tsv")"

# No device to measure: the key is not published at all, which is what the page
# reads as "fall back to the attributed numbers" rather than "the total is zero".
run_collector_at 30 "$T/state13" "$T/data13" "$T/ct2" /nonexistent \
    "TRAFFIC_PROC_NET_DEV=$T/netdev-noif" "TRAFFIC_WAN_IF=eth2" \
    "TRAFFIC_PROC_NET_ROUTE=/nonexistent" "$NO6"
chk "27h 设备不存在时不发布 iface"           "0" "$(grep -c '"iface"' "$T/state13/summary.json")"
chk "27i 设备不存在时不写接口累计"           "no" \
    "$([ -f "$T/state13/wan.tsv" ] && echo yes || echo no)"

# Whether the firewall offloads is always published, because it is what decides
# whether the attribution beside the total is a large share or a small one.
chk "27j 快照发布卸载状态"                   "0" \
    "$(sed -n 's/.*"offload":\([0-9]*\).*/\1/p' "$T/state10/summary.json")"

# The protocol buckets are the attribution's last resort, not applications: at
# about a third of the attributed traffic, listed among the applications they read
# as if an app called "SSL/TLS" had been used.
protoflag() {
    awk -v w="$1" 'BEGIN { RS = "{" }
        index($0, "\"name\":\"" w "\"") > 0 {
            print (index($0, "\"proto\":1") > 0) ? 1 : 0; exit
        }' "$2"
}
chk "27k 协议桶被打上 proto 标记"            "1" "$(protoflag 'SSL/TLS' "$T/state/summary.json")"
chk "27l 真实应用没有 proto 标记"            "0" "$(protoflag 'NetEase Music' "$T/state/summary.json")"

# A device that disappears mid-session.  The delta of the round it vanished in
# must not sit on disk and be drawn again by every later round - with an empty
# conntrack file the fallback sample is zero, so a repeated 5000 would mean the
# stale delta was reused, and the session total would keep growing on a device
# nobody can measure any more.
cat > "$T/netdev14" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth2: 5000000     4000    0    0    0     0          0         0   800000     3000    0    0    0     0       0          0
EOF
env UCI=/bin/true CT="$T/ctempty11" \
  TRAFFIC_QUERYLOG=/nonexistent TRAFFIC_LAN4=192.168.2. TRAFFIC_INTERVAL=2 \
  TRAFFIC_DATADIR="$T/data14" TRAFFIC_APPMAP="$T/apps.tsv" \
  TRAFFIC_CATEGORIES="$T/categories.tsv" STATE_DIR="$T/state14" \
  SELF_DIR="$(cd "$SELF/../root/usr/share/traffic" && pwd)" \
  "TRAFFIC_PROC_NET_DEV=$T/netdev14" "TRAFFIC_PROC_NET_ROUTE=$T/route" \
  TRAFFIC_PROC_NET_ROUTE6=/nonexistent \
  sh "$COLLECTOR" >/dev/null 2>&1 &
i14=$!
wait_rounds "$T/state14" 1
cat > "$T/netdev14" <<'EOF'
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
  eth2: 5005000     4100    0    0    0     0          0         0   801000     3000    0    0    0     0       0          0
EOF
wait_rounds "$T/state14" 2
: > "$T/netdev14"
wait_rounds "$T/state14" 3
kill "$i14" 2>/dev/null
wait "$i14" 2>/dev/null
sleep 0.3
chk "27m 设备消失后不再复用上一轮增量"       "0/0" \
    "$(sed -n '3p' "$T/state14/series10.tsv" | cut -f2,3 | tr '\t' '/')"
chk "27n 设备消失后会话总量不再增长"         "5000/1000" \
    "$(sed -n '1p' "$T/state14/wan.tsv")/$(sed -n '2p' "$T/state14/wan.tsv")"

# Change only RX, then recreate an interface with larger absolute counters.
(
    . "$T/collector-functions.sh"
    STATE_DIR="$T/identity"
    TRAFFIC_SYS_CLASS_NET="$T/sys"
    TRAFFIC_WAN_IF=eth2
    PROC_NET_DEV="$T/netdev-identity"
    mkdir -p "$STATE_DIR" "$T/sys/eth2"
    sample_dev() {
        echo "$1" > "$T/sys/eth2/ifindex"
        echo "eth2: $2 0 0 0 0 0 0 0 $3 0" > "$PROC_NET_DEV"
        iface_account
        tr '\n' / < "$STATE_DIR/wan.tsv" >> "$T/identity-results"
    }
    sample_dev 3 500 900
    sample_dev 3 2 920
    sample_dev 8 7000 9000
    sample_dev 8 7002 9001
)
chk "28 计数单向归零与同名接口重建" "0/0/2/20/2/20/4/21/" "$(cat "$T/identity-results")"

# Rounded wall seconds and monotonic milliseconds must share scan boundaries.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(dirname "$COLLECTOR")" python3 - "$T" <<'PYTHON'
import json, os, sys, time
from pathlib import Path
import window

os.chdir(sys.argv[1])
Path("epoch").write_text("test")
Path("devices.tsv").touch()
Path("window.tsv").write_text("#totals\t0\t0\n")
window.unifi.load = lambda: ("missing", {})
base = int(time.time()) - 30
def scan(end, tick, duration):
    Path("conntrack.json").write_text(json.dumps(dict(available=True, sampled_at=base+end,
        sample_mono_ms=tick, interval_ms=duration)))
    window.publish("auto", 10)
    return json.loads(Path("window.json").read_text())

assert scan(0, 10000, 0)["coverage"] == "unavailable"
a = scan(13, 22530, 12530)
b = scan(26, 35890, 13360)
assert a["start"] == base and a["end"] == b["start"] == base+13
assert b["end"] == base+26 and b["interval_ms"] == 13360
assert scan(26, 35890, 13360) == b
assert scan(29, 36900, 1000)["coverage"] == "unavailable"
PYTHON
chk "29 窗口边界连续、重放不变、断档不发布" "0" "$?"

# Never access a real NPU. Check the exact reply layout including 64-bit sums.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(dirname "$COLLECTOR")" python3 - <<'PYTHON'
import errno, ipaddress, struct, time
from unittest.mock import patch
import identity

a = ipaddress.ip_address("192.0.2.1")
b = ipaddress.ip_address("198.51.100.1")
batch = [(str(i), a, b, 2000+i, 443, 6, 2**32) for i in range(32)]
def reply(fd, cmd, buf, mutate=True):
    if cmd == 0xc2085273:
        struct.pack_into("<II", buf, 0, 8, 0x11111111)
        return 0
    assert cmd == 0xc8445274 and len(buf) == 2116
    for index in (0, 32, 35):
        struct.pack_into("<Q", buf, 1732 + index*8, 32 * 2**32)
    buf[2080:2112] = bytes([1])*32
    return 0

with patch.object(identity.fcntl, "ioctl", side_effect=reply) as call:
    expected = [(str(i), "SSL/TLS") for i in range(32)]
    assert identity.assist(0, batch, 0) == [] and not call.called
    assert identity.assist(0, batch, time.monotonic()+5) == expected and call.call_count == 1
    def old(fd, cmd, buf, *args):
        if cmd == 0xc8445274:
            raise OSError(errno.ENOTTY, "old driver")
        return reply(fd, cmd, buf)
    call.side_effect = old
    assert identity.assist(0, batch, time.monotonic()+5) == expected[:8]
    call.side_effect = lambda *args: 0
    try:
        identity.assist(0, batch, time.monotonic()+5)
    except ValueError:
        pass
    else:
        raise AssertionError("accepted corrupt accounting reply")
PYTHON
chk "30 CX0 批量校验、过期、旧驱动和错误回执" "0" "$?"

# A CT outage must only suppress directions whose nft bill actually committed.
# Preserve a previously billed B upload, even if the collector is restarted.
for target in acct.ct-overlap acct.abs clients.tsv; do
    (
        . "$T/collector-functions.sh"
        LAN6_AWK=$(cat "$SELF/../root/usr/share/traffic/lan6.awk") || exit 1
        STATE_DIR="$T/gap-$target"
        CFG_DATADIR="$STATE_DIR/history"
        UCI=/bin/true
        CFG_LAN4=10.0.0.
        uci_get() { echo 1; }
        hnat_accounting() { return 1; }
        acct_available() { return 0; }
        acct_sync() { return 0; }
        log() { :; }
        acct_read() {
            if [ "$1" = pre ]; then
                printf '10.0.0.1\t100\n10.0.0.2\t10\n'
            else
                printf '10.0.0.1\t0\n10.0.0.2\t0\n'
            fi
        }
        mv() {
            if [ "$3" = "$STATE_DIR/$target" ] && [ ! -f "$STATE_DIR/failed" ]; then
                touch "$STATE_DIR/failed"
                return 1
            fi
            command mv "$@"
        }
        init_state
        printf '10.0.0.2\t10\t0\t10\n' > "$STATE_DIR/clients.tsv"
        printf '10.0.0.2\t0\t1\n' > "$STATE_DIR/acct.ct-overlap"
        printf 'pre\t10.0.0.2\t10\n' > "$STATE_DIR/acct.abs"
        CT_CONTIGUOUS=0
        account_clients
        classify
        [ -f "$STATE_DIR/failed" ] && [ -s "$STATE_DIR/acct.off" ] &&
            [ ! -f "$STATE_DIR/sample.tsv" ] && [ "$ACCT_ON" = 0 ] || exit 1
        init_state
        CT_CONTIGUOUS=1
        printf 'ipv4|tcp|10.0.0.1|42000|192.0.2.1|443|z:0|id:1\t160\t300\nipv4|tcp|10.0.0.2|42000|192.0.2.2|443|z:0|id:2\t40\t50\n' > "$STATE_DIR/flow.delta"
        account_clients
        classify || exit 1
        [ "$CLIENT_LIMITED" = 1 ] && [ ! -e "$STATE_DIR/acct.ct-overlap" ] &&
            awk '$1=="10.0.0.1" && $2==460 && $3==300 && $4==160 {a++}
                 $1=="10.0.0.2" && $2==60 && $3==50 && $4==10 {b++}
                 END {exit !(a==1 && b==1)}' "$STATE_DIR/clients.tsv" &&
            awk '{u+=$2;d+=$3} END {exit !(u==200 && d==350)}' "$STATE_DIR/totals.tsv"
    )
    chk "31 $target 替换失败时只排除已入账方向" "0" "$?"
done

# Validate the actual snapshot, including a zero from a working CT source.
(
    . "$T/collector-functions.sh"
    STATE_DIR="$T/client-coverage"
    CFG_DATADIR="$STATE_DIR/history"
    UCI=/bin/true
    init_state
    WAN_IF=eth1
    printf '222\n333\n' > "$STATE_DIR/wan.tsv"
    write_summary && cp "$STATE_DIR/summary.json" "$T/missing.json" || exit 1
    CLIENT_CT_OK=1
    write_summary && cp "$STATE_DIR/summary.json" "$T/zero.json" || exit 1
    CLIENT_LIMITED=1
    printf '192.0.2.1\t33\t13\t20\n' > "$STATE_DIR/clients.tsv"
    write_summary && cp "$STATE_DIR/summary.json" "$T/limited.json" || exit 1
    for mode in absent malformed; do
        rm -f "$STATE_DIR/clients.tsv"
        if [ "$mode" = malformed ]; then printf '192.0.2.1\tbad\n' > "$STATE_DIR/clients.tsv"; fi
        write_summary && cp "$STATE_DIR/summary.json" "$T/$mode.json" || exit 1
    done
    python3 - "$T" <<'PYTHON'
import json,sys
from pathlib import Path
for case, coverage, value in [('missing','unavailable',0),('zero','observed',0),
                              ('limited','limited',33),('absent','unavailable',None),
                              ('malformed','unavailable',None)]:
    d=json.loads((Path(sys.argv[1])/(case+'.json')).read_text())
    assert d['client_coverage']==coverage, case
    assert d['iface']==dict(dev='eth1',down=222,up=333)
    assert d['totals'].get('client_bytes')==value,case
    assert d['totals'].get('client_count')==(1 if value else value),case
PYTHON
)
chk "32 客户端缺测、实测零、受限、账本异常均保留 WAN" "0" "$?"

echo
if [ "$fail" = 0 ]; then echo "=== 全部通过 ==="; else echo "=== 有失败 ==="; fi
exit "$fail"
