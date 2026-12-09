"""Read AP-to-station MPDU retry counts for the LuCI detail tabs."""
from collections import Counter, defaultdict
import fcntl
import json
import os
import re
import socket
import stat
import subprocess
import time

from radio_stats import _CACHE_LIMIT, retry_sample, station_counters, station_sightings

CACHE = "/var/run/luci-unifi-retries.json"
INTERVAL = 60
HEADER = ["MAC", "AID", "TxPackets", "RxPackets", "TXFail", "TXMpduRetry", "TXMsduRetry", "TxMsduDrop"]


class TableSample(dict):
    """Counts plus a small local diagnosis; never store driver log contents."""
    def __init__(self, reason, values=None):
        super().__init__(values or {})
        self.reason = reason


def table_counts(records, expected):
    counts = {}
    columns = 0
    for message in records:
        # /dev/kmsg escapes newlines embedded in a printk record.
        for line in message.replace(r"\x0a", "\n").splitlines():
            fields = line.split()
            if fields[:len(HEADER)] == HEADER:
                if columns:
                    return TableSample("overlapping_headers")
                columns = len(fields)
            elif columns and fields and fields[0].lower() in expected:
                mac = fields[0].lower()
                # stacountinfo prints AID with %-4d immediately before TxPackets.
                # A four-digit AID (e.g. 1024 on MLO) consumes the separator.
                body = line.lstrip()[len(mac):]
                if body.startswith("  ") and re.match(r"[0-9]{5}", body[2:]):
                    fields = [mac, body[2:6], *body[6:].split()]
                if (mac in counts or len(fields) != columns + 2 or fields[-3::2] != ["Mbps", "Mbps"] or
                        not all(word.isascii() and word.isdecimal() for word in fields[1:10])):
                    counts[mac] = None
                else:
                    counts[mac] = int(fields[5])
    valid = {mac: value for mac, value in counts.items() if value is not None}
    reason = ("no_header" if not columns else "no_matching_rows" if not counts else "malformed_rows" if not valid
              else "partial" if len(valid) != len(expected) else "complete")
    return TableSample(reason, valid)


def driver_table(ifname, expected):
    # This WEXT build prints the table to the kernel log. A private, non-draining
    # cursor starts at its end. Never inspect records from a previous invocation.
    fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
    try:
        os.lseek(fd, 0, os.SEEK_END)
        with subprocess.Popen(["iwpriv", ifname, "show", "stacountinfo"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                if proc.wait(timeout=2):
                    return TableSample("command_failed")
            except subprocess.TimeoutExpired:
                proc.kill()
                return TableSample("command_timeout")

        def messages():
            for _ in range(1024):
                try:
                    record = os.read(fd, 16384)
                except BlockingIOError:
                    break
                meta, _, msg = record.partition(b";")
                caller = next((v for v in meta.split(b",") if v.startswith(b"caller=")), None)
                if caller is None or caller == b"caller=T%d" % proc.pid:
                    yield msg.split(b"\n", 1)[0].decode("ascii", "replace")

        return table_counts(messages(), expected)
    finally:
        os.close(fd)


def sample_fallback(groups, counts, not_before=None, associations=None, ordinary=None, pending=None):
    # rpcd starts a process per call. Share each band dump across browsers and
    # polls, and only reuse values from the same live association.
    associations = associations or {}
    # Direct readings occur after not_before. Use that conservative lower
    # bound; a delayed RPC must not replace a newer table or direct reading.
    direct = {key: value for key, value in counts.items() if key in associations}
    fd = os.open(CACHE, (os.O_CREAT if groups else 0) | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            raw = stream.read(_CACHE_LIMIT + 1)
            cache = json.loads(raw) if len(raw) <= _CACHE_LIMIT else {}
        except (ValueError, RecursionError):
            cache = {}
        if not isinstance(cache, dict):
            cache = {}
        now = time.monotonic()
        changed = False
        if direct and not_before is not None:
            for band, row in cache.items():
                if not isinstance(row, dict) or type(row.get("time")) not in (int, float):
                    continue
                when = row["time"]
                if not now - INTERVAL < when <= not_before <= now:
                    continue
                marks, members, extra = row.get("associations"), row.get("members"), row.get("oid", {})
                if not all(isinstance(x, dict) for x in (marks, members, extra)):
                    continue
                for (name, mac), value in direct.items():
                    if members.get(mac) != name or marks.get(mac) != associations[name, mac]:
                        continue
                    old = extra.get(mac)
                    if (isinstance(old, list) and len(old) == 2 and type(old[0]) in (float, int)
                            and not_before <= old[0] <= now):
                        continue
                    stamp = marks[mac]
                    if stamp.startswith("mlo:"):
                        verified = row.get("mlo_verified")
                        if isinstance(verified, dict):
                            verified.pop(mac, None)
                        if pending is not None:
                            pending[name, mac] = (band, when, stamp, [not_before, value])
                    extra[mac] = [not_before, value]
                    row["oid"], changed = extra, True
        for band, stations in groups.items():
            previous = cache.get(band, {})
            if not isinstance(previous, dict) or type(previous.get("time")) not in (int, float):
                previous = {}
            when = previous.get("time", -INTERVAL)
            age = now - when if now - INTERVAL < when <= now else INTERVAL
            members = {mac: name for mac, (name, _) in stations.items()}
            requested = previous.get("requested", previous.get("members"))
            expected = {**members, **(ordinary or {}).get(band, {})}
            refresh = age >= INTERVAL
            if 5 <= age < INTERVAL and members != requested:
                # OID availability can change without a station joining or
                # leaving. Do not discard a complete, still-valid ordinary
                # cohort merely because a different subset needs the table.
                stamps = previous.get("associations")
                refresh = not (previous.get("members") == expected and isinstance(stamps, dict) and all(
                    (key := associations.get((name, mac))) and not key.startswith("mlo:") and stamps.get(mac) == key and
                    retry_sample(previous, name, mac, stations[mac][1] if mac in stations else None,
                                 now, not_before, key) is not None
                    for mac, name in expected.items()))
            if refresh:
                try:
                    saved = driver_table(next(iter(members.values())), expected)
                except OSError:
                    saved = TableSample("read_error")
                cache[band] = {"time": now, "stations": saved, "members": expected, "requested": members,
                               "probe": getattr(saved, "reason", "unknown"),
                               "associations": {mac: associations[name, mac] for mac, name in expected.items()
                                                if (name, mac) in associations and mac in saved}}
                if pending is not None:
                    for mac, stamp in cache[band]["associations"].items():
                        if stamp.startswith("mlo:"):
                            pending[members[mac], mac] = (band, now, stamp, None)
                previous, age, changed = cache[band], 0, True
            for mac, (name, uptime) in stations.items():
                value = retry_sample(previous, name, mac, uptime, now, not_before, associations.get((name, mac)),
                                     fresh=age == 0)
                if value is not None:
                    counts[name, mac] = value
        if changed:
            stream.seek(0)
            json.dump(cache, stream, separators=(",", ":"))
            stream.truncate()


def confirm_mlo_samples(pending, confirmed):
    """Seal only this call's original samples. Never extend the table TTL or wait."""
    wanted = [(name, mac, *spec) for (name, mac), spec in pending.items() if (name, mac) in confirmed]
    if not wanted:
        return
    try:
        fd = os.open(CACHE, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r+") as stream:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                return
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raw = stream.read(_CACHE_LIMIT + 1)
            cache = json.loads(raw) if len(raw) <= _CACHE_LIMIT else None
            if not isinstance(cache, dict):
                return
            dirty = False
            now = time.monotonic()
            for name, mac, band, when, stamp, override in wanted:
                row = cache.get(band)
                if (not isinstance(row, dict) or row.get("time") != when or not now - INTERVAL < when <= now or
                        not isinstance(row.get("members"), dict) or row["members"].get(mac) != name or
                        not isinstance(row.get("associations"), dict) or row["associations"].get(mac) != stamp or
                        not isinstance(row.get("oid", {}), dict) or row.get("oid", {}).get(mac) != override):
                    continue
                marks = row.setdefault("mlo_verified", {})
                if isinstance(marks, dict) and marks.get(mac) is not True:
                    marks[mac], dirty = True, True
            if dirty:
                stream.seek(0)
                json.dump(cache, stream, separators=(",", ":"))
                stream.truncate()
    except (OSError, ValueError, RecursionError, UnicodeError):
        pass


def station_retries(vaps, not_before=None, associations=None, before=None, pending=None):
    counts = {}
    sightings = station_sightings(vaps)
    if not sightings:
        return counts
    by_mac = Counter()
    for (_, mac), n in sightings.items():
        by_mac[mac] += n
    groups = defaultdict(dict)
    ordinary = defaultdict(dict)
    ready_bands = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for vap in vaps:
                band, name = vap["radio"], vap["name"]
                port = (name, vap.get("bssid"), vap.get("essid"), band)
                prior = before.get(port) if before is not None else None
                for sta in vap.get("sta_table", ()):
                    mac = sta["mac"]
                    # The ioctl response confirms the station MAC, not a link ID.
                    # Do not publish one ambiguous sample on several radios.
                    if by_mac[mac] != 1:
                        continue
                    stamp = (associations or {}).get((name, mac))
                    if stamp and not stamp.startswith("mlo:"):
                        ordinary[band][mac] = name
                    value = station_counters(sock, name, mac).get("tx_retries")
                    if value is not None:
                        counts[name, mac] = value
                    elif re.fullmatch(r"ra[ixe]?[0-9]{1,3}", name):
                        groups[band][mac] = (name, sta.get("uptime"))
                        if before is None or (prior and prior[1][3].get(mac, (0,))[0] in (1, 2)):
                            ready_bands.add(band)
        # In strict mode a cold pre-census cannot publish these station rows.
        # Do not spend the entire shared table interval on an unbound sample.
        # Mixed/warm bands retain the same rate limit and original membership.
        groups = {band: rows for band, rows in groups.items() if band in ready_bands}
        if groups or (counts and associations):
            sample_fallback(groups, counts, not_before, associations, ordinary, pending)
    except OSError:
        pass
    return counts
