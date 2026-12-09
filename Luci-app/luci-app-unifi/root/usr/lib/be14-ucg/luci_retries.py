"""Read AP-to-station MPDU retry counts for the LuCI detail tabs."""
from collections import Counter, defaultdict
import fcntl
import json
import os
import re
import socket
import subprocess
import time

from radio_stats import station_counters, station_sightings

CACHE = "/var/run/luci-unifi-retries.json"
INTERVAL = 60
HEADER = ["MAC", "AID", "TxPackets", "RxPackets", "TXFail", "TXMpduRetry", "TXMsduRetry", "TxMsduDrop"]


def table_counts(records, expected):
    counts = {}
    columns = 0
    for message in records:
        # /dev/kmsg escapes newlines embedded in a printk record.
        for line in message.replace(r"\x0a", "\n").splitlines():
            fields = line.split()
            if fields[:len(HEADER)] == HEADER:
                if columns:
                    return {}  # Two overlapping dumps cannot be attributed reliably.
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
    return {mac: value for mac, value in counts.items() if value is not None}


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
                    return {}
            except subprocess.TimeoutExpired:
                proc.kill()
                return {}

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


def sample_fallback(groups, counts, not_before=None):
    # rpcd starts a process per call. Share each band dump across browsers and
    # polls, and only reuse values from the same live association.
    fd = os.open(CACHE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            cache = json.load(stream)
        except ValueError:
            cache = {}
        now = time.monotonic()
        changed = False
        for band, stations in groups.items():
            previous = cache.get(band, {})
            age = now - previous.get("time", -INTERVAL)
            saved = previous.get("stations", {})
            members = {mac: name for mac, (name, _) in stations.items()}
            if not 0 <= age < INTERVAL or (age >= 5 and members != previous.get("members")):
                try:
                    saved = driver_table(next(iter(members.values())), members)
                except OSError:
                    saved = {}
                cache[band] = {"time": now, "stations": saved, "members": members}
                previous, age, changed = cache[band], 0, True
            # A previous RPC's sample may predate this association ticket.
            # Do not force a new driver dump merely to fill missing values.
            if not_before is not None and previous.get("time", 0) < not_before:
                continue
            for mac, (name, uptime) in stations.items():
                if mac in saved and previous.get("members", {}).get(mac) == name and (
                        age == 0 or isinstance(uptime, int) and uptime > age):
                    counts[name, mac] = saved[mac]
        if changed:
            stream.seek(0)
            json.dump(cache, stream, separators=(",", ":"))
            stream.truncate()


def station_retries(vaps, not_before=None):
    counts = {}
    sightings = station_sightings(vaps)
    if not sightings:
        return counts
    by_mac = Counter()
    for (_, mac), n in sightings.items():
        by_mac[mac] += n
    groups = defaultdict(dict)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for vap in vaps:
                band, name = vap["radio"], vap["name"]
                for sta in vap.get("sta_table", ()):
                    mac = sta["mac"]
                    # The ioctl response confirms the station MAC, not a link ID.
                    # Do not publish one ambiguous sample on several radios.
                    if by_mac[mac] != 1:
                        continue
                    value = station_counters(sock, name, mac).get("tx_retries")
                    if value is not None:
                        counts[name, mac] = value
                    elif re.fullmatch(r"ra[ixe]?[0-9]{1,3}", name):
                        groups[band][mac] = (name, sta.get("uptime"))
        if groups:
            sample_fallback(groups, counts, not_before)
    except OSError:
        pass
    return counts
