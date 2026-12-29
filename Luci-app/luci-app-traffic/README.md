# luci-app-traffic

Per-application traffic statistics for OpenWrt / ImmortalWrt, in the style of a
UniFi gateway: an application name, an icon, and how many bytes went down and
up — measured **on the router**, so it still works for traffic that a proxy
hides from an upstream gateway.

At viewport widths up to 52rem, the NPU / TOPS and DPDK sampling cards
start collapsed. Larger screens start with both open. Live updates preserve
each card’s state until the page is reloaded.

The WAN RPC reports sample age in milliseconds from the router's uptime.
The browser deducts request time from the five-second lifetime. The rate
expires even when a follow-up request stalls. Older RPCs still use wall time.

## Accounting and identification

WAN interface counters, connection deltas and optional host counters run in all
modes. Use the existing Traffic RPC to set the identification mode, e.g.
`ubus call luci.traffic setIdentification '{"mode":"auto"}'`. A saved change takes
effect on the next collector round and preserves byte baselines and history.

| Identification | Query logs | Visible packets |
|---|---|---|
| Automatic (default) | Existing AdGuard Home and dnsmasq files | UDP DNS, TLS SNI, HTTP Host |
| AdGuard Home only | AdGuard Home file only | TLS SNI, HTTP Host |
| Independent | None | UDP DNS, TLS SNI, HTTP Host |

Traffic never changes the resolver, turns on query logging or restarts PassWall.
DNS log offsets, passive sessions and connection associations have a separate
scope per mode. Switching clears active hints. Previous measurements keep their
original attribution. The getSummary response includes the active mode and
available sources. Counters remain available when observations fail.

## How it works

1. **Connection counters** come from `/proc/net/nf_conntrack`. The collector
   prefers paired `bytes_total=` / `packets_total=` lifetime counters and a
   kernel `traffic_id=` when available. They survive nlbwmon's netlink counter
   resets; ordinary `bytes=` / `packets=` remain a supported, explicitly less
   complete fallback. The collector samples every `traffic.settings.interval`
   seconds (default 10). An optional bounded `/proc/net/nf_conntrack_closed`
   snapshot supplies final counters and short connections between scans.
   On firmware with `/proc/net/nf_conntrack_closed_recent`, Traffic 2.0.1-r13 and
   later read the newest records first and stop at the last committed sequence. The
   initial scan establishes a baseline. A gap or ring overflow still reduces
   coverage, and an incomplete or out-of-order update cannot advance the cursor.
   The updated MT798x 25.12 kernel retains one spare snapshot and copies only the slots
   changed since that buffer was last used. The kernel still locks the ring
   while refreshing it. A cold or concurrent open without a spare, or a full
   ring of changes, can still require copying all 2,048 entries.
2. **Domains** come from validated per-client A/AAAA replies, including
   CNAME chain expiry. The optional LAN observer matches visible HTTP Host
   and TLS ClientHello SNI to the outbound TCP tuple. It stores no payload,
   credentials, cookies or URLs in its snapshots.
3. **Attribution** prefers connection evidence over an unambiguous answer
   from the same client. A kernel lifetime ID keeps that association on the
   original connection. Hints are never borrowed from a different client.
   When neither endpoint identifies a client, only an original source
   matching a router address qualifies for the router counter. This includes
   ordinary local sockets and may include proxy tunnels. A prefix miss alone
   leaves the delta unassigned. The original CT baseline still advances.
   For inbound DNAT, the translated LAN endpoint comes from the reply tuple.
   The counter baseline retains the original source and destination.
4. **Names** — every flow gets a name, in this order:
   1. `/etc/traffic/apps.tsv`, matched against the **host name exactly** first
      (AdGuard Home reports `music.163.com`, so sub-domain rules work) and then
      against the **longest matching domain suffix**;
   2. `/etc/traffic/categories.tsv`, longest suffix match — hardware and
      advertising domains then read as `CDN` / `Ads` / `Games` instead of a
      meaningless host name;
   3. the registrable domain itself: a website is identified by its domain,
      which is what the reader actually recognises;
   4. failing all of that (no DNS answer at all), a **protocol bucket** derived
      from protocol and port — `SSL/TLS`, `QUIC`, `HTTP`, `DNS`, `STUN`,
      `RTSP`, `Email`, `Other`. That is why an unnamed encrypted flow shows up
      as `SSL/TLS` rather than disappearing into an "unknown" heap.

   The two catalogues are large (see below), so they are **not** read on every
   poll: a host name is resolved once, when it is first seen, and the answer is
   cached in `/tmp/traffic/namemap.tsv`. The poll path then reads only that
   cache, which is what keeps a 32,000-key catalogue from costing more than the
   accounting itself. Replacing the catalogue (an upgrade) invalidates the
   cache. The collector resolves current DNS names and names pinned to
   connections in the same identity epoch before replacing the old map.

5. **Per-host counters** (the `accounting` option, on by default). Everything
   above is conntrack and DNS, which cannot be the whole story: a conntrack
   entry can be missed when the table is full, `nf_conntrack_acct` can be off,
   and a domain resolved by the proxy rather than locally leaves no DNS answer
   to name the flow with. So the client **totals** come from a byte counter per
   host, created in a small nftables table of its own (`inet traffic_acct`):

   | direction | hook | match |
   |---|---|---|
   | upload | `prerouting`, priority `raw` | `iifname <lan> ip saddr <client>` |
   | download | `postrouting`, priority `101` | `oifname <lan> ip daddr <client>` |

   Upload is matched by source and download by destination, and no packet
   matches both, so a directly routed download is not counted twice. Filtering
   on the LAN interface is what keeps the proxy's own sockets out of it, since
   those leave by the WAN device.

   This is the idea behind **wrtbwmon** — account per host with firewall
   counters rather than with conntrack — but deliberately **not** its hook
   choice. wrtbwmon counts in the `FORWARD` chain.
   That cannot work here: passwall's own nft table has only `prerouting` and
   `output` base chains, and every proxied connection ends in `tproxy to :port`
   or `redirect to :port`, both of which hand the connection to a local socket.
   Proxied client traffic therefore goes `PREROUTING → INPUT` and never reaches
   `FORWARD` — and AdGuard Home's DNS redirect leaves `PREROUTING` the same way.
   A `FORWARD` counter would miss exactly the bulk it was added to measure.
   (`wrtbwmon`'s `readDB.awk` is also gawk-only: it dispatches on `ARGIND`,
   which busybox `awk` does not have, so on this target it would silently do
   nothing at all.)

   The download hook must be `postrouting` and not `prerouting` for the same
   reason: the download half of a proxied connection is produced by a local
   socket and leaves through `OUTPUT`, so it never appears in `prerouting`.

   The counters are the client totals; the application breakdown stays
   conntrack-based, and the page reports both, so the share of traffic that
   could not be attributed is visible instead of hidden. With no `nft`
   installed, or with `accounting` set to `0`, the client totals fall back to
   conntrack and the page says so.

   In automatic accounting mode offloaded connections use conntrack deltas
   including hardware writeback where available. PPE and DPDK diagnostics
   are separate observations and never increase the WAN or application totals.

   The collector publishes a connection delta only after saving its new
   baseline. After a counter outage, the first successful nft read sets
   a fresh baseline and conntrack covers that round when available.
   If nft counted traffic while conntrack was unavailable and the collector
   then switches to conntrack, the recovered delta can overlap earlier bills.
   For that one scan it skips only the client addresses and directions nft
   already counted. This can undercount new bytes in an inseparable interval.
   Application totals still use the full conntrack delta.

   During a conntrack gap, the collector keeps a temporary copy of the
   previous direction mask until the client ledger rename commits. A failed
   rename or an interrupted collector restores that mask and requests a new
   nft baseline. Recovery runs before the next scan, including after a
   process restart. This protects the live ledger in RAM. It does not
   reconstruct lost history or provide storage across power loss.

   In the summary, `client_coverage` is `unavailable` when neither source
   supplied a bill and `limited` for conservative overlap exclusions.
   `observed` records that a counter source supplied this round. An
   absent field makes no completeness claim. The view keeps positive legacy
   readings and accepts explicit zero with a confirmed counter source.
   Session coverage never masks WAN counters or archived client rows.
   CT window coverage is separate.
   When WAN and CT samples are both missing the rate series skips the point.

### Identity and coverage

The observer listens on the LAN device without promiscuous mode. A kernel filter
selects UDP/53 and initial requests on TCP 80, 8000, 8080, 8880, 443, 8443
and 9443. It accepts up to 1024 candidate packets per second, reads at most
4096 bytes per packet and retains at most 8192 observations in RAM. It checks
the DNS transaction ID, question, endpoints and reply lifetime. DNS TTLs are
capped at 600 seconds. The dnsmasq reader starts at EOF, pairs new queries with
replies and limits hints to 60 seconds. Log reads are capped at 512 KiB and
4096 lines per source per round. Both independent and automatic modes work
without a resolver log.

Client names use a verified IP-to-MAC mapping from ARP, NDP and valid DHCP
leases. A local alias in `/etc/traffic/clients.tsv` (one MAC followed by a
space and a display name per line) overrides static DHCP names and lease names.
The association list labels unnamed Wi-Fi stations. The session groups IPv4
and IPv6 addresses only when the MAC agrees. The underlying history retains
address totals. A detected IP owner change invalidates associations for that
address and suppresses the ambiguous name for the session.

The CT lifetime ledger is the sole total. A source breakdown needs verified
per-direction software and PPE writeback tags from the same connection.
No source tags means unavailable. Global PPE readings are for reconciliation
only. The bounded terminal cursor also remembers retired lifetimes to reject
stale live replays, without suppressing other connections on the same tuple.

The read-only troubleshooting command `ubus call luci.traffic getPathTotals`
returns the latest verified gateway interval without client identities.
The dashboard does not request this breakdown. Software, verified PPE
writeback and unknown bytes partition the CT interval. They never augment
WAN, application or client totals. When source tags are unavailable,
ordinary accounting continues.

Optional CX0 work requires a persistent root, this boot's successful recovery
and separate operator approval. Traffic never generates an approval. Without
one, ordinary software classification and accounting continue. Each eligible
sample permits one bounded batch of up to 32 direction slots. The host checks
all returned subtotals. Only ENOTTY permits the smaller legacy command.
Peak load at 95% pauses work. Recovery requires all five cores below 90%.
Uncertain exchanges leave a veto across restarts. Removing a veto requires
independent recovery verification.
No NPU firmware or forwarding mode is loaded or changed by Traffic.
The native `npu-cache` helper shares one snapshot between the collector and
LuCI. A reader accepts a snapshot younger than 15 seconds. A cold reader
waits up to 400 ms for another writer and allows the provider two seconds.
The collector allows twelve seconds. Age includes provider time, and a
failed refresh preserves the last successful timestamp. The separate CX0
load guard always checks the live five-core report.

On devices reporting TOPS, the Traffic classification note shows the latest
collector receipt or the reason submission was skipped. Verified ACC6 or
FLOW entries describe a bounded subset of connection deltas. The counts
are independent of DPDK mirror frames and the PPE forwarding rate.
With DPDK r18, the mirror card also shows the capture socket drop rate.
It uses the kernel socket packet count, including drops and queued frames.
An absent or empty denominator leaves the rate unknown. Mirror counts do
not feed the WAN chart, connection totals or PPE writeback ledger.

Flow state lives in `/tmp/traffic`. Once an hour the traffic of that hour is
appended to `<datadir>/hourly.tsv`, which is the persistent history. The live
counters are **not** reset by that: the page shows the session, and a session
that fell back to zero at the top of every hour read as traffic going missing.
The hour is worked out as the difference between the live counters and a
snapshot taken at the previous roll (in `/tmp/traffic/arch`), so each row in the
history still holds exactly one hour.

## Installation

```
opkg install luci-app-traffic      # 24.10
apk add luci-app-traffic           # 25.12, when built with CONFIG_USE_APK
```

The collector is enabled by default (`/etc/config/traffic`, `option enabled 1`)
and runs after the network is up. Nothing else needs configuring: the LAN
device and prefix are detected automatically. The package uses `libjson-c`
for native helpers. `python3-light` and `python3-ctypes` support the
collector worker, the in-process native library and the reference observer.

## Versioning

Package revisions increment `PKG_RELEASE` within the 2.0.2 line. The build
injects the complete version into the collector and the status strip.
Starting in 2.0.1-r14, each round derives its local hour from the recorded Unix
timestamp. The sample, hourly archive, live row and summary share that time.

## Configuration
| Option | Default | Meaning |
|---|---|---|
| `enabled` | `1` | run the collector |
| `interval` | `10` | seconds between samples (minimum 2) |
| `datadir` | `/etc/traffic` | where `hourly.tsv` (the history) is kept |
| `identification` | `auto` | `auto`, `adguard` or `independent` |
| `querylog` | auto | AdGuard Home's `querylog.json` |
| `dnsmasq_log` | auto | dnsmasq's query log, automatic mode only |
| `lan4` / `lan6` | auto | Auto uses all valid LAN address prefixes. Manual lists accept space-separated IPv4 or IPv6 CIDRs and legacy text prefixes. |
| `self` | auto | the box's own LAN addresses (space-separated); their flows are tunnel traffic, not a client |
| `accounting` | `auto` | per-host nftables counters for the client totals; `0` falls back to conntrack alone |
| `appmap` | `/etc/traffic/apps.tsv` | the application catalogue |
| `retention_days` | `7` | how much hourly history to keep |
| `top_apps` / `top_clients` | `300` / `20` | how many entries the snapshot carries |
| `resolve_interval` | `30` | batch interval for new names without matching traffic |
| `dnsmap_max` | `50000` | upper bound on the `(client, host, ip)` map |
| `purge_size_mb` | `100` | history is dropped when the data directory passes this size (see below) |

Every option can also be set through the environment (`TRAFFIC_INTERVAL`,
`TRAFFIC_QUERYLOG`, …), which is how the offline tests drive it.

### The history is bounded by the collector, not by a button

There is deliberately no "clear" button on the page. Clearing is housekeeping,
and a button on a dashboard is an invitation to throw the history away by
accident; it also cannot be undone, which is a poor fit for a single click next
to the numbers.

After each successful hourly commit, the collector retains the latest
`retention_days` × 24 distinct hour keys (168 by default). Setting the value
to zero disables this trim. The two series have separate point limits.
At local midnight on the first day of a new month the first collector scan
starts a new accounting period. It clears stored history, period totals and
history peaks. A sample spanning midnight belongs to its sampling date.
The marker `.traffic-month` in the data directory permits catch-up on startup.
A first install seeds the marker without discarding existing history.
The live totals are in RAM and also start over after a router reboot.
At startup the size guard (`purge_size_mb`, 100 MB by default) clears only
stored history. Both operations are logged by the collector.

Absolute WAN and nft counters, connection lifetime baselines and active
name pins survive the monthly reset. Cache maintenance preserves labels for
current DNS evidence and connections that outlive their DNS records.

### Collector execution

Install the package built for the router's architecture. The native reader
uses the lifetime counters and descending closed ring. After startup it
compares a nonempty scan with AWK on identical input before taking over.
Only the reference result is billed on that scan. After 4096 native scans
the collector repeats this check on the next eligible nonempty snapshot.
It checks that PPE credits follow their corresponding delta rows in order.
A mismatch keeps AWK until restart. Missing kernel support, ring gaps,
counter resets and ambiguous keys use the reference reader. See `logread -e traffic`.

The LAN observer runs as a separate C process. It opens a cooked packet
socket with protocol zero, attaches the kernel filter and then binds to
the selected interface. A device, mode, token or interface-index change
discards the pending queries, TLS fragments and name cache together.
The observer writes only the existing private `observed.json` snapshot.

Identity and window publishing run sequentially in one collector-owned
Python interpreter. It loads `libtraffic.so` once to bind TCP observations
to connection lifetimes, project DNS and catalogue entries onto active
flows, and group the gateway window. A single callback resolves each
distinct address in the window against consecutive owner snapshots.
The C code retains the 48 largest groups in stable order, folds the rest
into overflow and reconciles both byte totals. C reads complete dnsmasq
log windows and handles DNS responses from AdGuard with the same parser
as the passive observer. Python retains the file cursor and AdGuard JSON,
base64 and timestamp decoding. Only new hints are indexed when refreshing
an ordered cache. For more than 256 resolver
records, C reads the current identity snapshot in bounded blocks and merges
DNS, passive and dual-stack hints into the ordered DNS map. Python owns
expiry, address reuse, dual-stack policy and the identity epoch. C also
parses the three PPE ledgers and validates cumulative byte and packet
budgets. C computes each engine's interval deltas, signed unsettled changes
and totals, rejecting resets and unsafe totals. Python checks boot identity,
scan alignment, coverage and CT evidence before publishing. The worker
compares large cached UniFi catalogues in 64 KiB blocks and publishes the
same window payload it has already encoded for the rpcd size check.
The fallback parser uses the same PPE read and timestamps. Unsupported
input or a missing library uses the Python reference implementation.
Each operation reloads current evidence and has its
own deadline. An unacknowledged identity request suppresses the current
evidence. The next successful scan checks the identity epoch before
reusing any pinned names. Two consecutive failures of the same operation
switch the collector to one-shot helpers until restart. The worker
retires after 4096 operations. Starting the service with `TRAFFIC_NATIVE=0`
selects the Python observer and worker implementations and the AWK
connection reader. The collector also accepts `TRAFFIC_RESIDENT=0` in its
environment to run one-shot Python helpers. Hourly history stays in
`hourly.py`.

On the Linux cloud build host, run `python3 tools/native-selftest.py`
from the package directory with a C compiler, make and the json-c
development headers installed. It builds in a temporary directory,
compares the kernel filter bytecode and replays synthetic packets, flow
IDs, resolver logs, DNS maps, cache projections, PPE ledgers, signed interval
deltas and window snapshots against
the Python reference. For the 2,048-row window and 50,000-row DNS snapshot
and map it reports CPU time per scan and peak process
RSS for each implementation in a separate process. These are build-host
measurements. Actual router CPU load and memory usage require device sampling.
It requires no packet socket, root privileges or router access.

## The catalogue

`/etc/traffic/apps.tsv` and `/etc/traffic/categories.tsv` are generated, not
hand-written. **1,669 application and site names** over ~32,000 keys, plus category rules:

| File | Rows | What it holds |
|---|---|---|
| `apps.tsv` | 32,015 | `<name>` `<TAB>` `<key>` `<TAB>` `H\|S` — `H` matches the host name exactly, `S` matches it as the longest domain suffix |
| `categories.tsv` | 10,384 | `<Category>` `<TAB>` `<key>` — suffix match only, used when no application claimed the host |

Both are built by `tools/build-catalog.js` from two upstream projects, because
neither is enough alone:

* **[domain-list-community](https://github.com/v2fly/domain-list-community)**
  (MIT) — 1,539 service files, the broadest domain coverage, but its file names
  are slugs (`googlefcm`, `2kgames`) and it composes services with `include:`;
* **[ios_rule_script](https://github.com/blackmatrix7/ios_rule_script)**
  (GPL-2.0) — 666 per-service rule sets whose directory names are already brand
  names (`XiaoHongShu`, `Epic`, `AppStore`, `AppleFirmware`) and which cover the
  game clients, app stores and Apple/macOS services.

```
node tools/build-catalog.js          # re-download, regenerate tables and icons
node tools/build-catalog.js --skip-icons
```

It also copies brand logos from
[dashboard-icons](https://github.com/homarr-labs/dashboard-icons),
[Iconify's logos collection](https://iconify.design),
[selfhst/icons](https://github.com/selfhst/icons) and
[simple-icons](https://simpleicons.org), matched by slug and, when that fails,
by prefix or substring so that `Sina` finds `sinaweibo`. Anything still missing
gets one more attempt through [Iconify's search
API](https://iconify.design/docs/api/search.html), accepted only when the icon it
returns actually names the application. The remaining names keep their letter
avatar — a logo is never invented.

Two rules keep the tables readable rather than merely large. Sources that are
*routing bundles* rather than products (`ChinaMax`, `Global`, `Proxy`, the
advertising and privacy blocklists) are excluded outright — the `Privacy`
bundle alone claimed 39,896 keys, over half the catalogue, and would have shown
every tracker as one row. And when two services claim the same key, the smaller
rule set wins, so `play.google.com` reads as *Google Play* rather than *Google*;
a small curated layer fixes the brands whose only upstream owner is a bundle
(`taobao.com` is listed under `alibaba` and nowhere else).

## Cost on the router, and on the page

The tables are large and the page polls while it is open, so both ends are
built to do nothing when nothing changed.

**On the router**, one poll (measured at 2,000 conntrack flows, 5,000 resolved
host names, 400 applications):

| Stage | Cost | Note |
|---|---|---|
| `poll_ct` | dominant | parsing `/proc/net/nf_conntrack` is the floor; it is what the accounting *is* |
| `classify` | small | reads the cached name map, not the catalogue |
| `write_summary` | small | the heaviest N are selected inside awk, so no `sort`/`head` pipeline is spawned |
| `resolve_names` | rare | reads the 786 KB catalogue only for host names never seen before |

Uncached names matching measured traffic can trigger one catalogue lookup
per batch, even with the page closed. Other new names wait for the next
`resolve_interval` or an explicit `resolveNow` request. Unresolved names
fall back to the available protocol evidence.

For dual-stack clients, a DNS observation can follow a client between IPv4
and IPv6 only when two consecutive LAN neighbour snapshots agree on the
same MAC and the DNS answer is still valid. Leases alone do not establish
this link. Ambiguous names do not receive site-level attribution.

**On the page**, the DOM is updated rather than rebuilt. A refresh reuses the
row it already has for each application and only writes the cells whose text
actually changed. Measured over a 100-row table, second refresh:

| | rebuild (before) | reuse (now) |
|---|---|---|
| nodes created, data unchanged | 1,060 | **0** |
| nodes created, every byte changed | 1,060 | **0** |
| nodes created, values *and* order changed | 1,060 | 52 |
| `Image` objects created | 100 | **0** |
| `L.resource()` calls | 100 | **0** |

The icon count is the one that matters for memory: an `<img>` per row per
refresh means the browser decodes the same 100 SVGs again every five seconds.
Now each icon is created once, when its row first appears, and kept.

Two cheap gates sit in front of that. A refresh whose snapshot has not advanced
(the collector writes every 10 s, the page polls every 5 s) returns before
touching the DOM, and a hidden tab skips the fetch entirely until it is shown
again.

**The donut and the chart are built with `createElementNS`.** LuCI's `E()` ends
up in `document.createElement()`, which never produces an SVG element — a chart
built that way is created without complaint, passes every syntax check, and then
renders as nothing at all. `tools/page-render-selftest.js` drives the real
`draw()`/`drawSeries()`/`drawStatus()` with a stub DOM that records namespaces
and asserts what actually landed in the tree, which is the only way this class
of bug shows up off-device.

**A status strip explains the state of the collector** — running or not, how old
the snapshot is, the interval, how many conntrack entries and host names it has,
how many names are waiting to be resolved, which layer produced the client
totals and which collector build is running. Each reading is its own soft grey
chip, so a label and its value read as one item instead of a long row where the
eye has to work out which caption belongs to which number. An empty page is
otherwise a dead end: "no traffic yet", "the service is not running" and "the
counters are not available" all look identical. The query log path is not shown:
it is a configuration detail the page acts on, not something a reader can use,
and it crowded out the readings that do say what is wrong.

**On the RPC path**, `getSummary` hands the snapshot file straight to the caller
instead of parsing it with jshn and serialising it again. The collector writes
it write-to-temp-then-rename, so a reader never sees a partial file, and the
round trip was only ever validating a file this package wrote itself.

## The page

Found under **Services → 流量统计** (`admin/services/traffic`).

The initial render starts six reads independently. The session is labeled
when used while a selected archive is unavailable or empty. Each history
chunk has a 4.5 s deadline. Late replies cannot replace a newer selection.
On a refresh error, a previous reading shows its time. The WAN meter and
passive mirror expire after 5 and 8 seconds respectively. An empty chart
keeps its axes without drawing a zero line. Hardware panels use the existing
52 rem breakpoint once, then preserve the reader's own choices.

For offline verification run `node tools/history-transfer-selftest.js` and
`node tools/first-paint-selftest.cjs <luci-feed> <argon-css-dir> [unpacked-root]`
with Playwright and Chromium. The browser uses synthetic RPC replies.

The layout follows the Argon theme's card style: translucent blurred panels,
rounded corners, a soft shadow, and the theme's own primary colour as the
accent when it defines one (`var(--primary)`), with bright fallbacks so it also
looks right on the default theme. Dark mode is honoured through the class Argon
sets on `<body>`. Nothing depends on Argon-only class names.

Each application keeps a colour derived from **its own name**, never from its
rank, so the donut, the legend and the table always agree and nothing changes
colour just because the order moved. Two names that hash to the same slot are
separated in name order, which is likewise rank-independent.

* **Hero card** — total carried by clients, down/up rates, and the range
  selector. The range defaults to **one day**, which is the window the total, the
  donut, the table and the chart all describe. The two rates are the current
  live rates in every range; the range changes the totals and chart window, not
  what the rate means. There is no reset button (see
  [above](#the-history-is-bounded-by-the-collector-not-by-a-button)).
* **Throughput card** — down/up over time, drawn as plain SVG. Its tier is not a
  second choice: the curve is the selected range at a coarser granularity, so the
  page carries **one** range control instead of two that could be set to
  disagree. The page opens on the day tier, and "since start of period" — which is not a
  window at all — keeps it, so the curve does not shrink to an hour when the
  table is switched to the session. **10 s points for the last hour** (the sharp view — a burst keeps its
  shape), **1 min points for 12 h and for the last day** (the same file, two
  lengths), and **1 h points for the last week**. The minute
  and hour tiers live in `<datadir>` (`series60.tsv`, `series1h.tsv`) so they
  survive a reboot; the 10 s tier is session state in `/tmp`. A quiet round is
  recorded as a zero point rather than skipped. Points use actual timestamps;
  missing intervals break the curve and its fill. The curves show interval
  averages. From 2.0.1-r15 the vertical axis also covers measured one-second peaks.
  Coloured triangles mark each direction's highest sample in its time bucket.
  From 2.0.1-r16, if at least ten intervals have traffic and 90% of those intervals
  fit in the bottom sixteenth of the scale, a labelled logarithmic axis
  expands low rates while retaining zero. Both curves, peak markers and ticks
  use the same mapping. Otherwise, when the full scale exceeds four times the
  average scale, a labelled split reserves the lower 70% for averages. A colour key
  names the two curves under the header, because they often differ by orders of
  magnitude and a small upload curve would otherwise read as a stray line.
* **Donut card and throughput card** — the composition and the curve are the two
  halves of one row, equal width from the same `calc(50% - .5rem)`, with the
  collector state above them, the readings above the list, and the list last. The
  card order is set with flex `order`, so it lives in one place instead of being
  whatever order the cards happen to be built in. This was a grid placed by named
  areas first, which reads better but did not survive a real browser: the area
  template was ignored and the columns fell back to `auto`, so every card shrank
  to its own content and the page came out as a ragged left-aligned stack. There
  is deliberately **no `gap`** anywhere in the page layout either — flex `gap`
  needs Safari 14.1, and a browser without it drops the spacing silently, so the
  gutter is a margin on the left half. Below the tablet width the halves go full
  width, in the same order.
* **Donut card** — the ten largest applications with a matching legend. It used
  to be a full-width block above the table, and before that a column beside the
  table; as half of the row with the curve, the legend still spreads sideways
  instead of being squeezed into one narrow column. Named slices below 0.5% of
  the headline total join **Attributed**; the complete application
  rows remain in the table. **Unattributed** stays separate and neutral. All
  percentages use the headline total. Names that arrive in the snapshot —
  applications, site names and the protocol buckets (`SSL/TLS`, `QUIC`,
  `Other`) — are shown exactly as the collector wrote them and are deliberately
  not translated. They are data rather than interface copy: one snapshot is read
  by every language, and a bucket renamed in the browser would stop matching the
  same bucket in the snapshot, the hourly archive and the logs, which is what
  makes a log line or a screenshot checkable against the page. Only the two
  names the page invents — **Attributed** and **Unattributed** — are localized.
* **List card** — application, total and share, received, sent, busiest client,
  device count; 100 rows kept in the DOM, so a page left open all day does not
  grow. The column widths live in a `<colgroup>`: under `table-layout:fixed` those
  are the widths the browser actually uses, and a percentage on the cells could be
  overridden by the theme, which collapsed the name column to its own ellipsis
  while the byte columns — the widest of which holds "528 KiB (32.4%)" — took the
  rest of the card. The name now takes whatever the icon and the `TYPE` tag leave,
  the tag never wraps into two stacked characters, the row backgrounds are set
  explicitly so the theme's stripes cannot show through the tinted total row, and
  each column's caption is aligned with its own data — the theme centres every
  cell, which left "总量" in the middle of its column while the figure under it
  hugged the right edge. Numbers are centred, the two text columns are left
  aligned, and every cell carries the same padding.
  Below the tablet width the list scrolls sideways rather than squeezing the names;
  on a phone the busiest-client and device-count columns drop out.
* **Footer card** — proxy tunnel total, client total, and the identification
  rate (client or connection evidence, legacy matches, unidentified).

Column and caption strings are spelled out on purpose ("Application name",
"Total traffic", "Received"): the one-word msgids (`Application`, `Total`,
`Down`, `Up`, `Clients`) are translated by luci-base itself and its text wins at
runtime, so `Application` came out as *应用层* — a firewall term, not a label for
a list of apps.

## Icons

The package ships **1,503 SVG files** (about **2.90 MiB** uncompressed; the
0.1.102 set was 900 files / 2.17 MiB). This includes brand artwork, category
glyphs, and 18 explicitly neutral placeholders; file count is not brand coverage.

| Kind | Count | Source | Rendered as |
|---|---|---|---|
| Brand logos | catalogued in `SOURCES.tsv` | [dashboard-icons](https://github.com/homarr-labs/dashboard-icons), [Iconify](https://iconify.design), [selfhst/icons](https://github.com/selfhst/icons), [simple-icons](https://simpleicons.org) and locally curated sources | the product mark |
| Category / protocol glyphs | 71 Lucide assets plus other generic icons | [lucide-static](https://lucide.dev) (ISC) and sources recorded in `SOURCES.tsv` | line art in muted grey, plus a `TYPE` tag in the list |

The two kinds are deliberately not interchangeable. A brand logo answers *which
product*, a glyph answers *what kind of traffic* — SSL/TLS, QUIC, HTTP, DNS,
STUN, RTSP, CDN, Media, Games, Ads, Tracker, IPTV… A bucket row is drawn with
its glyph, an italic muted name and a `TYPE` tag, so it can never be mistaken
for an application.

Brand icons are keyed by the application name: lower-cased with runs of
non-alphanumerics turned into dashes (`YouTube` → `youtube.svg`, `China Mobile`
→ `china-mobile.svg`). The page loads
`/luci-static/resources/traffic/icons/<name>.svg` and keeps its coloured letter
avatar until that file has actually loaded, so a missing icon is invisible
rather than broken. Both the image and the avatar occupy the same 26 px box, so
row rhythm never shifts.

The local `icons/domains.tsv` index maps **875 source-verified site domains** to
packaged artwork, including their subdomains. It is loaded once with the icon
indexes; SVG images are requested for rendered rows, not all 1,503 files.
For a bare domain, the page can also reuse an already packaged logo with the same
root name (for example, `stripe.com` uses `stripe.svg`). A short, verified alias
list groups related domain rows under their service and lets the reader expand
the original domain traffic; a shared CDN is kept separate. If an icon index
arrives after the first table render, visible rows try again. Unknown domains
retain their exact name and a two-letter fallback mark. The browser never asks
a third-party favicon service for each row. Additional packaged icons can be
added with a matching `SOURCES.tsv` provenance row and then checked with
`node tools/check-icons.js`.

### 自动网站图标缓存（1.1.8）

无需任何设置。包内图标优先；未收录网站由路由器后台获取 favicon，网页与手机 App 共用 `/traffic-site-icons/websites.tsv` 索引及图片。获取失败保留旧图标；没有旧图标时显示域名前两个字母和固定配色。

缓存查询先匹配精确主机名，再匹配已识别后缀边界内最近的父域，例如 `api.example.com` 可以复用 `example.com`。不跨已列出的公共后缀和托管租户边界；未知后缀只匹配精确域名。父域缓存不覆盖包内品牌图标。

- 自动选择已挂载、可写的 NVMe；无可用 NVMe 时放在 `/tmp/traffic-site-icons`，缓存不写系统闪存。`/www/traffic-site-icons` 只建立发布缓存的符号链接。
- 每分钟最多处理一个网站，使用独占进程锁；整个任务最多 20 秒，单次 HTTPS 请求最多 4 秒。与流量采集并行，不增加常驻进程，不阻塞实时速率。
- 每小时扫描 `totals.tsv` 中完整的网站清单并生成待处理快照，不按流量排名截取前 256 个网站。每分钟沿游标继续处理一个缺失或到期站点，缓存淘汰后也不会反复处理前几个网站而遗漏后面的站点。
- 单图下载最多 64 KiB，总缓存最多 16 MiB（按磁盘分配量计入图片，并动态预留索引、失败记录与临时替换空间）。最多保留 4096 条缓存记录；下载队列覆盖全部已发现网站，容量不足时淘汰旧记录。网页和手机完整读取已有索引。
- 成功缓存 7 天后按需更新，失败至少 24 小时后再试；未活跃超过 7 天的记录清理。索引仅在内容变化时原子替换，避免重复写入。
- 只访问 HTTPS 公网 IPv4 / IPv6 地址，固定经过校验的 DNS 结果，每种地址最多尝试 4 个，由 curl 在同一次下载中选择可连接的地址；每次传输总时限仍为 4 秒。不跟随重定向、不发送代理、Cookie 或路由器凭据。当前接受 PNG / ICO，并检查图标尺寸；主动内容 SVG、其他格式及无法访问的站点使用已有图标或字母回退。
- `/tmp` 占用 RAM，重启后丢失；NVMe 缓存可跨重启保留。16 MiB 是上限，并非预分配量；对于 4 GB 内存约为 0.4%，Lua / curl 运行时内存另计。

实际占用可查看 `cat /tmp/traffic/website-icons.metrics`：包含自动目录、实际分配字节数、记录数量、候选网站数 `candidate_sites`、全量扫描时间 `scan_at`、Lua 堆内存与该轮 CPU 时间。Lua 堆不等于进程 RSS，也不包含 curl；整机峰值需在路由器运行采集任务时测量 `/proc/<pid>/status`。本机策略测试不能代替 MT7988 实测。

Direct filename matching covers **835 / 1,669 catalogue names** and **77.7% of
catalogue rules**. The actual page resolver, including aliases, covers
**839 / 1,669 names** and **78.4% of catalogue rules**. These counts include
category/neutral glyphs and do not measure observed traffic or unique brands.
The domain index additionally gives raw site rows a path to artwork even when
their names are absent from the catalogue. All 875 mappings are tested through
the actual page resolver by `node tools/icon-resolution-selftest.js`.

The expansion lock `tools/site-icons.tsv` records 595 extra selections: 579
have site domains, while 16 are game/platform marks available by explicit
application name (some are reserved for future catalogue entries). A packaged
PlayStation model icon does not imply that traffic can identify that console
model. Dedicated game host rules cover Honkai Star Rail, Honkai Impact 3rd,
Zenless Zone Zero and Wuthering Waves without relabelling shared publisher hosts.
`node tools/expand-icons.js` maintains the set and its domain index.

Legacy untraceable icons were replaced with recorded upstream artwork or
explicit neutral placeholders. Reviewed replacements are pinned in
`tools/icons-local`; the generator preserves their complete provenance rows.
It no longer accepts prefix/substring brand matches (for example BlueDriver
for Blued or Stoat for STO Express). `check-icons.js` rejects unknown or empty
source metadata. Source records point to upstream terms; they are not a blanket
licence grant for third-party trademarks.

Where an upstream set states its licence the row carries it, as an SPDX id with
the URL that states it: the Iconify sets are recorded from the icon-sets
`collections.json` index, which is the only place they declare one - the
per-collection JSON the glyphs themselves come from has no licence field at
all. The sets do not agree with each other, which is why the column is filled
rather than waved at: `cbi` is CC BY-NC-SA 4.0 while `cib` is CC0-1.0, and
`arcticons` is share-alike. `check-icons.js` rejects a set that carries two
different licences or that falls back to "see the collection licence", so a set
nobody has verified fails instead of being described vaguely.

Uncovered names retain their avatar. To add an icon by hand,
put an SVG in `htdocs/luci-static/resources/traffic/icons/`, record its source
in `root/usr/share/traffic/icons/SOURCES.tsv`, and run
`node tools/check-icons.js --write` to refresh the index. No page code change is
needed when its filename matches the service slug. The manifest ships with the
package but outside the web directory: it is a licensing record for the
redistributed artwork, nothing on the router reads it at runtime, and a 210 KiB
table does not need to be served to every LAN client. The icons themselves stay
in `htdocs/` because the page loads those.

Note that `currentColor` is replaced with an explicit grey when a glyph is
saved, and a monochrome brand mark is pinned to the same grey: an SVG loaded
through `<img>` does not inherit the page colour, so `currentColor` would
resolve to black and disappear in dark mode.

Icons remain the trademarks of their owners and are used here only to identify
the corresponding service. The licences the bundled sets declare are recorded
per row in `root/usr/share/traffic/icons/SOURCES.tsv`; check them before
redistributing.

## Realtime network and counter integrity

The overview shows WAN download/upload in Mbps and RX/TX packets per second.
It requests `getLive` with `{"compact":1}` to omit the five-minute series from
each reply. The full series remains available via `ubus call luci.traffic getLive`.
One procd worker reads the same WAN device for every browser. Rates use
monotonic elapsed time. Missed ticks, counter resets and device recreation
produce gaps and a fresh baseline. The sampler checks each history row before
it can replace an older point. Gaps take up a slot but carry no weight in
the average.
Closing the page stops sampling after the 60-second watch expires. The default
one-second path never scans conntrack, nft rules, PPE flow tables or hardware MIBs.

The overview can send the revision of a fully received hourly snapshot on
the first chunk request. When the boot, time range and published sequence
still match, rpcd replies with `unchanged` and skips aggregation and transfer.
The page requests a full snapshot after 30 seconds even if the revision is
unchanged. Clients that omit the revision always receive a full transfer.

For up to 500 new host names the collector uses a disposable index in RAM.
It reads only the shards needed for the host names and their suffixes.
Replacing either catalogue invalidates the index and the resolved names.
Large batches and incomplete shards use the original TSV lookup.

The connection scan calculates small deltas directly when both counters have
at most 15 decimal digits. It uses decimal string subtraction for larger
uint64 values to retain single-byte changes above the exact integer range.

On the matching 24.10 kernel, unique connection IDs prevent a reused tuple from
inheriting old counters. The optional closed-connection ring recovers final
snapshots and connections that begin and end between scans; buffer overflow,
expired watches and missing records have explicit metadata in the private
`/tmp/traffic/conntrack.json` diagnostic snapshot. This is
separate from hardware read-clear accounting and does not establish that every
last packet in flight was captured. Older kernels still work with reduced
coverage. Upgrading an old baseline does not recredit existing lifetime bytes.

While the page is open, the regular collector also caches the optional NPU
provider once per round. Browsers read that shared cache. Five-core utilization
and loaded firmware information are displayed when the provider supplies them;
unavailable measurements are distinct from zero. NPU busy time, WAN throughput
and attributed connection bytes remain separate measurements.

Offline regressions for these paths:

```sh
node tools/realtime-view-selftest.js
node tools/tops-selftest.js
node ../../tools/router-status-boundary-test.js
```

### Sustained traffic alerts

The collector checks the WAN port and local conntrack on each round, including when LuCI is closed. Active thresholds appear in the traffic overview. The system log records each activation and recovery with the measured rate. Only valid consecutive samples count towards a transition.

| UCI option in `traffic.settings` | Default | Measurement |
| --- | ---: | --- |
| `alert_pps` | 100000 | Combined RX and TX packets per second on the measured WAN port |
| `alert_cps` | 1000 | Newly observed local conntrack entries per second, including available final records |
| `alert_drops` | 10 | Combined RX and TX drops per second from the same interface counters |
| `alert_seconds` | 30 | Minimum duration for activation and recovery, with at least two valid intervals |

Set a rate threshold to zero to disable its alert. Recovery requires the rate to stay below 80% of the threshold. Port recreation, counter resets and sampling gaps start a fresh measurement interval. A directly bridged client can bypass local conntrack. The UCG provides per-client application attribution for traffic it routes.

## Limitations — read before trusting the numbers

* **Partial visibility.** ECH, DoH, DoT, QUIC, shared hosting and tunnels can
  hide the destination. The observer does not decrypt traffic. Fragmented IP,
  IPv6 extensions, out-of-order TCP and long or split requests may be missed.
  A visible name is a hint about a connection, not proof of the foreground app.
  Conflicting names fall back to protocol buckets. Hardware-only forwarding
  may bypass the observer. Device counters can exceed attributed traffic.
* Historical client addresses can be reused. Resolve an uncertain device
  against its MAC before treating a range summary as a device history.
* The hourly history lives on the writable root. Add it to the sysupgrade keep
  list if you want it to survive an upgrade.

## Files

| Path | Purpose |
|---|---|
| `/usr/share/traffic/collector.sh` | sampling, attribution, snapshot |
| `/usr/share/traffic/connections.awk` | connection deltas and counter quality metadata |
| `/usr/share/traffic/realtime.sh` | one-second WAN sampling worker |
| `/tmp/traffic/live.json` | bounded five-minute WAN rates and PPS |
| `/tmp/traffic/catalog-v1/` | disposable index for application and category rules |
| `/tmp/traffic/conntrack.json` | bounded private counter coverage diagnostics |
| `/tmp/traffic/npu.json` | shared optional NPU telemetry cache |
| `/usr/share/traffic/observer` | native LAN observation process |
| `/usr/share/traffic/observations.py` | reference observer and DNS decoding |
| `/usr/share/traffic/libtraffic.so` | TCP lifetime lookup, DNS map merging and projections, PPE parsing and window aggregation |
| `/usr/share/traffic/identity.py` | source selection, device names and CX0 matching |
| `/etc/init.d/traffic` | procd service for the collector |
| `/usr/libexec/rpcd/luci.traffic` | snapshot, hourly aggregation, reset |
| `/www/luci-static/resources/view/traffic/overview.js` | the page |
| `/etc/config/traffic` | settings |
| `/etc/traffic/apps.tsv` | application catalogue (`name`, `key`, `H\|S`) |
| `/etc/traffic/categories.tsv` | domain suffix → category (CDN, Games, Ads, …) |
| `/etc/traffic/hourly.tsv` | per-hour history (the persistent totals) |
| `/etc/traffic/series60.tsv` | 1-minute throughput for the last 24 h |
| `/tmp/traffic/series10.tsv` | 10-second throughput for the last hour |
| `/tmp/traffic/namemap.tsv` | host name → resolved name (the catalogue cache) |
| `/tmp/traffic/version` | state schema; a change rebuilds the live counters (see below) |

The live counters in `/tmp/traffic` are running totals, so a change in what they
mean cannot be applied to numbers already accumulated. `version` records the
schema they were built with: when it does not match the collector, the client,
application, router and attribution counters are dropped and rebuilt on the next
sample. The history in `<datadir>` (`hourly.tsv`, `series60.tsv`) and the
conntrack baseline (`flow.state`) are left alone, so the change costs the
session's totals, not the day's chart.

Not installed, but shipped in the repository for regeneration and verification:

| Path | Purpose |
|---|---|
| `tools/build-catalog.js` | rebuild both catalogues and the icon set from upstream |
| `tools/collector-selftest.sh` | offline regression: every attribution path, the box's own addresses, the state schema |
| `tools/page-render-selftest.js` | offline rendering check (SVG namespace, chart, status strip) |

### 旁路采样

PPE 增量与 Wi-Fi 路径观察由 DPDK 后台保留。Traffic 只显示基本采样统计，样本不重复计入 WAN 和历史账本。

## Client application and website interval (r32)

Read the interval through
`ubus call luci.traffic getWindow` with Traffic read access. The router
keeps one private RAM snapshot. Treat `id` as an opaque deduplication
key. `start`, `end` and `expires` are Unix seconds. Since r41, each
window starts at the preceding scan’s recorded end. Use `interval_ms`
for the elapsed time measured by the monotonic clock. `up` and `down` are
bytes from the client perspective. Rows and totals describe the same
conntrack interval, including a possible remainder row. Keep them separate
from WAN counters, Wi-Fi station totals, hardware samples and history.

The first scan establishes the baseline. Replaying a scan preserves the
published window and its ID. A new scan after a clock discontinuity may
only establish a baseline. For a connection with a lifetime ID and byte
totals, each direction keeps its highest observed total across regressions.
The affected interval reports limited coverage.
A client requires a stable MAC on
two consecutive observations. Unknown owners retain anonymous totals.
The short window can recover after IP reuse once the new owner is stable.
Session totals for a reused address stay anonymous. Where the kernel supplies
traffic IDs, each observed TCP host is bound to one connection lifetime.
Ambiguous simultaneous lifetimes cannot claim that observation.
A site may come from a visible per-flow host hint or a client-specific
DNS association. A shared IP can support an application label while the
site stays blank. Protocol buckets do not imply an application. Router
services, LAN-local traffic and outer proxy connections are excluded.
The view requires a routed client leg visible to conntrack. Bridged or
hardware-only traffic may be missing. Limited coverage flags incomplete
counters, missing closed flows or grouped overflow. A stale snapshot is
unavailable.

The snapshot stays on this device. The BE14 AP inform channel continues
to carry wireless statistics. Import of external application or website
usage into UniFi Network requires a supported controller ingestion API.

### UniFi catalogue and client paths

The local window uses the offline application ID and name list shipped by
`luci-app-unifi` in `/usr/share/unifi/dpi-applications.json` when no local
override exists. This snapshot contains no client data and needs no login.
Installing it does not enable reporting. A malformed override blocks matching
until repaired or removed. To use a controller-specific catalogue, pipe the
complete JSON array of ordered GET /v1/dpi/applications pages (offset, count,
totalCount, data) to `python3 -B /usr/share/traffic/unifi.py`. Each data row
needs an integer id and a name. The importer atomically replaces
`/etc/traffic/unifi-applications.json` only after a complete import. Refresh it
when changing controllers. Direct unique names take priority over a small
list of explicit aliases. The local getWindow response records dpi_match as name or alias.
The overview neither polls this endpoint nor displays diagnostic identifiers.
Missing, unknown or ambiguous names leave both dpi_id and dpi_match unset.
The catalogue does not establish traffic recognition or category membership.
No controller credentials or uploads are needed by Traffic.

The window's wifi field is true for verified local stations, false for a
unique physical bridge path and null for conflicting or missing evidence.
A wired path may lead to another AP. When available, mtwifi-links supplies
live MLD affiliations for the same BSSID and a currently associated link
on the same bridge without VLAN filtering. Neither link
counters nor AP uplink bytes are added to the conntrack window.

### IPv6 accounting (r53)

The collector reads all valid global GUA and ULA addresses on the LAN device each scan. It uses their actual prefix lengths, including non-nibble masks. Tentative, DAD-failed, expired and link-local addresses do not create a prefix. A deprecated address with positive valid lifetime still belongs to the network. A failed address query discards partial output. No heuristic ULA or delegated parent prefix is substituted. A LAN CIDR override replaces autodetection. A same-prefix neighbor on a different interface cannot create an nft rule. The CIDR identifies an address range, not a particular station or physical path.

CT, attribution, the gateway window and optional CLI fallback share lan6.awk. The WAN service stays interface-based. Old nft rules continue advancing absolute baselines while out of scope, without crediting those bytes to clients. Changes are observed at scan boundaries. A CT scan containing IPv6 without usable prefixes marks lan6_missing and limits window coverage. Existing archive files are not reclassified. Run tools/lan6-selftest.py offline.

For each successful scan, `conntrack.json.attribution` partitions observed
CT bytes into client, router and unknown bytes. Unknown directions follow
the original/reply tuples. They never increase the router or client totals.
Conflicting IPv6 neighbour interfaces or link addresses veto a LAN match.
Missing neighbours alone do not disprove a routed prefix. A valid window
copies the partition and reports limited coverage for unknown bytes. Its
gateway rows are a subset of CT client bytes. WAN and nft counters remain
separate. No backfill is attempted when a prefix returns.

Only a successful IPv6 neighbour dump can clear a conflict. If the dump
fails, even after emitting rows, the collector discards it and marks IPv6
deltas unknown for that scan. CT and nft baselines still advance. The
optional CLI aggregate is unavailable until it has a fresh baseline.
A successful empty dump permits prefix-based routing again. The WAN
interface meter remains independent.
