#!/bin/sh
# Does roll_hour archive a busiest-client row for each application?
#
# It must, in both counter modes.  The block that writes those rows once sat
# inside the "elif clients.tsv" branch of the client rewrite, which is only
# reached when acct.tsv is empty - that is, only when the per-host nft counters
# are off.  On a router running them no archived hour carried a busiest client,
# so every range view drew a dash in the client column while the session view
# filled it.  Nothing about the page could show that, because the reader was
# correct and the writer was unreachable.
#
# The function is extracted from collector.sh rather than copied, so the test
# cannot drift away from the code it is checking.

# Deliberately no "set -e" and no "set -u".  roll_hour reads files that do not
# exist yet on the first hour (arch/router is written at the end of it), and it
# reads tunables the collector defines at startup (SERIES1H_MAX and friends).
# Either option would abort the harness on something the product treats as
# normal, and this test is about which rows reach the archive.

# COLLECTOR_SRC exists so the same checks can be pointed at an older revision:
# a test that cannot be made to fail on the broken version proves nothing.
SRC="${COLLECTOR_SRC:-$(cd "$(dirname "$0")/.." && pwd)/root/usr/share/traffic/collector.sh}"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

start=$(grep -n '^roll_hour() {' "$SRC" | cut -d: -f1)
[ -n "$start" ] || { echo "FAIL roll_hour not found in $SRC" >&2; exit 1; }
end=$(awk -v s="$start" 'NR > s && /^[a-zA-Z_][a-zA-Z0-9_]*\(\) \{/ { print NR - 1; exit }' "$SRC")
[ -n "$end" ] || { echo "FAIL could not find the end of roll_hour" >&2; exit 1; }
sed -n "${start},${end}p" "$SRC" > "$T/roll_hour.inc"
grep -q '^roll_hour() {' "$T/roll_hour.inc" || { echo "FAIL extraction produced no function" >&2; exit 1; }

fail=0
chk() {
    # name expected actual
    if [ "$2" = "$3" ]; then
        printf 'ok   %s\n' "$1"
    else
        printf 'FAIL %s: expected [%s] got [%s]\n' "$1" "$2" "$3" >&2
        fail=1
    fi
}

# The rest of the collector is stubbed: this test is about where the row is
# written, so everything that only reacts to the archive is switched off.  A
# missing stub would show up as a command-not-found on stderr, not as a pass.
log() { :; }
publish_current() { :; }
write_summary() { :; }
prune_hourly() { :; }
prune_dnsmap() { :; }
json_escape() { printf '%s' "$1"; }
record_sample() { :; }

STATE_DIR="$T/state"
CFG_DATADIR="$T/data"
SERIES1H_MAX=168
mkdir -p "$STATE_DIR" "$CFG_DATADIR"
export STATE_DIR CFG_DATADIR
sed -n '/^app_clients() {/,/^}/p' "$SRC" >> "$T/roll_hour.inc"
. "$T/roll_hour.inc"

# One application with a busiest client, and the totals the app rows come from.
# totals.tsv is <name> <up> <down>; the archive snapshot holds the same shape.
printf 'YouTube\t100\t900\n' > "$STATE_DIR/totals.tsv"
mkdir -p "$STATE_DIR/arch"
printf 'YouTube\t0\t0\n' > "$STATE_DIR/arch/totals.tsv"
printf '1\n' > "$STATE_DIR/router.tsv"
printf 'YouTube\t192.168.2.50\t700\nYouTube\t192.168.2.51\t300\n' > "$STATE_DIR/ac.tsv"

# First hour uses nft. The shared ledger contains 1000 client bytes.
printf '192.168.2.50\t1000\t100\t900\n' > "$STATE_DIR/clients.tsv"
printf '192.168.2.50\t100\t900\n' > "$STATE_DIR/acct.tsv"
: > "$CFG_DATADIR/hourly.tsv"
roll_hour
chk 'counters on: an apptop row is archived' 1 \
    "$(grep -c 'apptop' "$CFG_DATADIR/hourly.tsv" || true)"
chk 'counters on: the row names the busiest client' 1 \
    "$(grep -c 'apptop	YouTube	192.168.2.50	700	2$' "$CFG_DATADIR/hourly.tsv" || true)"

printf 'YouTube\t192.168.2.50\t700\nYouTube\t192.168.2.51\t500\n' > "$STATE_DIR/ac.tsv"
printf 'YouTube\t100\t1100\n' > "$STATE_DIR/totals.tsv"
# Keep the old nft file while the client ledger grows via conntrack.
printf '192.168.2.50\t1700\n' > "$STATE_DIR/clients.tsv"
: > "$CFG_DATADIR/hourly.tsv"
roll_hour
chk 'source switch: archive only the new client bytes' 700 \
    "$(awk -F'\t' '$2=="client" {print $4}' "$CFG_DATADIR/hourly.tsv")"
chk 'counters off: an apptop row is archived' 1 \
    "$(grep -c 'apptop' "$CFG_DATADIR/hourly.tsv" || true)"

chk 'new hour selects only a client with new bytes' 1 \
    "$(grep -c 'apptop	YouTube	192.168.2.51	200	1$' "$CFG_DATADIR/hourly.tsv" || true)"
# The interface and router totals are differenced in the shell, not in awk, and
# a byte count above 2 GiB has to survive that too.  awk's %d was fixed for
# exactly this reason, but these deltas never pass through awk: they are
# $((...)) results handed straight to printf, so nothing in the collector suite
# covers them.  How wide the shell's arithmetic is belongs to the platform, not
# to this script - BusyBox ash computes in 64 bits where it is built that way
# and in 32 where it is not, and a 32-bit build wraps these deltas, after which
# the `-ge 0` clamp turns them into zero and the hour is archived wrong with
# nothing to show for it.  Asserting the result here means a target that cannot
# do it fails loudly instead.  If this ever fails, the deltas have to move into
# awk like every other byte count in the collector.
printf '9000000000\n' > "$STATE_DIR/router.tsv"
printf '1000000000\n' > "$STATE_DIR/arch/router"
printf '7000000000\n3000000000\n' > "$STATE_DIR/wan.tsv"
printf '1000000000\n500000000\n' > "$STATE_DIR/arch/wan.snap"
: > "$CFG_DATADIR/hourly.tsv"
roll_hour
chk 'a router delta above 2 GiB is archived in full' 1 \
    "$(grep -c '	router	proxy	8000000000	0$' "$CFG_DATADIR/hourly.tsv" || true)"
chk 'a wan delta above 2 GiB keeps both directions' 1 \
    "$(grep -c '	wan	-	6000000000	2500000000$' "$CFG_DATADIR/hourly.tsv" || true)"

[ "$fail" = 0 ] || exit 1
echo 'rollhour-selftest: all checks passed'
