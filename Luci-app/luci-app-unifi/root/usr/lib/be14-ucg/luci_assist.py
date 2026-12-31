# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only, opt-in local observations. Never append these bytes to Inform."""

import contextlib
import fcntl
import ipaddress as ip
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path

TRAFFIC = Path("/tmp/traffic/window.json")
DPDK = Path("/usr/libexec/luci.dpdk-control")
LEGACY_DPDK = Path("/usr/libexec/rpcd/luci.dpdk")
CACHE = Path("/var/run/unifi-assist.json")
INTERVAL = 15

ERRORS = (
    ValueError,
    OSError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
    OverflowError,
    ImportError,
    RecursionError,
    subprocess.SubprocessError,
)


def count(n):
    if type(n) is not int or not 0 <= n < 2**53:
        raise ValueError("invalid counter")
    return n


def mac(value):
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9a-fA-F][02468aAcCeE](?::[0-9a-fA-F]{2}){5}", value)
        and value != "00:00:00:00:00:00"
    ):
        return value.lower()
    return None


def label(value):
    if isinstance(value, str) and 0 < len(value) <= 96 and value.isprintable():
        return value.strip()
    return ""


def writeback(data):
    """Verify Traffic's optional CT source partition without adding any bytes."""
    proof = data["ct_sources"]
    coverage = proof["coverage"]
    if count(proof["schema"]) != 1 or coverage not in ("observed", "partial"):
        raise ValueError("unsupported CT source partition")

    missing = 0
    if "attribution" in data:
        # The gateway window is a subset of the classified client traffic.
        ledger = data["attribution"]
        clients = count(ledger["client_bytes"])
        missing = count(ledger["unknown_bytes"])
        if (
            clients + count(ledger["router_bytes"]) + missing
            != count(ledger["observed_bytes"])
            or missing != count(ledger["unknown_orig"]) + count(ledger["unknown_reply"])
            or ledger["coverage"] != ("partial" if missing else "classified")
            or data["up"] + data["down"] > clients
        ):
            raise ValueError("inconsistent CT attribution")

    rows = data["rows"]
    # Older windows only carry totals. If any row supplies a partition,
    # require it on every row, including overflow and unconfirmed traffic.
    detailed = "attribution" in data or any("ct_sources" in row for row in rows)
    keys = ("software", "ppe_written", "unknown")
    written = unknown = 0
    for direction in ("up", "down"):
        totals = {k: count(proof[direction][k]) for k in keys}
        if sum(totals.values()) != data[direction]:
            raise ValueError("CT source totals disagree")
        if detailed:
            sums = dict.fromkeys(keys, 0)
            for row in rows:
                parts = row["ct_sources"][direction]
                values = {k: count(parts[k]) for k in keys}
                if sum(values.values()) != row[direction]:
                    raise ValueError("CT row totals disagree")
                for key in keys:
                    sums[key] += values[key]
            if sums != totals:
                raise ValueError("CT rows disagree with sources")
        written += totals["ppe_written"]
        unknown += totals["unknown"]

    if unknown and coverage == "observed":
        raise ValueError("inconsistent CT coverage")
    if data["coverage"] == "limited" or missing:
        coverage = "partial"
    result = dict(writeback_coverage=coverage, writeback_unknown=unknown)
    # Partial observations can prove a positive lower bound, never a zero.
    if written or coverage == "observed":
        result["writeback"] = written
    return result


def window(data, now, tick):
    """Use a single reconciled Traffic interval. Repeated polls never accrue bytes."""
    start, end, expires, ms, stamp, up, down = (
        count(data[k])
        for k in (
            "start",
            "end",
            "expires",
            "interval_ms",
            "sample_mono_ms",
            "up",
            "down",
        )
    )
    rows = data["rows"]
    age = tick - stamp
    if (
        count(data["schema"]) != 1
        or data["source"] != "conntrack"
        or data["coverage"] not in ("observed", "limited")
        or not 0 < start < end <= now < expires
        or not 0 < stamp <= tick
        or not 0 < ms <= 300000
        or abs((end - start) * 1000 - ms) > 2000
        or age >= min(90000, (expires - end) * 1000)
        or abs((now - end) * 1000 - age) > 3000
        or not isinstance(rows, list)
        or len(rows) > 49
    ):
        raise ValueError("expired or unsupported interval")
    sums = [0, 0]
    unattributed = 0
    owners = {}
    for row in rows:
        a, b = count(row["up"]), count(row["down"])
        sums[0] += a
        sums[1] += b
        owner = mac(row.get("mac"))
        if not owner or row.get("evidence") in ("overflow", "unconfirmed"):
            unattributed += a + b
            continue
        item = owners.setdefault(
            owner,
            {
                "up": 0,
                "down": 0,
                "apps": defaultdict(int),
                "name": label(row.get("device")),
            },
        )
        item["up"] += a
        item["down"] += b
        # No websites, destinations or exported DPI IDs. Never invent an app from port 443.
        app = (
            label(row.get("application"))
            if row.get("evidence") in ("client_dns", "flow_hint", "label_only")
            else ""
        )
        name = app or (
            label(row.get("protocol")) if row.get("evidence") == "transport" else ""
        )
        item["apps"][name] += a + b
    if sums != [up, down]:
        raise ValueError("window totals disagree")
    for obj in owners.values():
        obj["apps"] = sorted(obj["apps"].items(), key=lambda x: -x[1])
    stats = {
        "ms": ms,
        "end": end,
        "remaining": min(
            (expires - now) * 1000, (expires - end) * 1000 - age, 90000 - age
        ),
        "total": count(up + down),
        "skipped": unattributed,
        "limited": data["coverage"] != "observed",
    }
    # CT writeback is already included in total. An absent or damaged partition
    # can never establish a hardware zero or invalidate application accounting.
    with contextlib.suppress(*ERRORS):
        stats.update(writeback(data))
    return stats, owners


def command(*args):
    data = json.loads(
        subprocess.check_output(
            ["/sbin/ip", "-j", *args], timeout=1, stderr=subprocess.DEVNULL
        )
    )
    if not isinstance(data, list) or len(data) > 4096:
        raise ValueError("unexpected address table")
    return data


def addresses():
    # Older be14-ucg installations still provide the original ip reader.
    links = None
    with contextlib.suppress(ImportError, AttributeError):
        import native_collect
        links = native_collect.addresses("br-lan")
    if links is None:
        links = command("addr", "show", "dev", "br-lan")
    return [
        ip.ip_interface((r["local"], r["prefixlen"]))
        for link in links
        for r in link["addr_info"]
        if r.get("scope") == "global" and r["prefixlen"] > 0
    ]


def bindings():
    # Each side of the observation window must read its own table, even
    # when the DPDK monitor already supplied the byte counters.
    direct = None
    with contextlib.suppress(ImportError, AttributeError):
        import native_collect
        direct = native_collect.lan_neighbors("br-lan")
    neighbours = command("neigh", "show", "dev", "br-lan") if direct is None else ()
    entries = command("-6", "route", "show", "dev", "br-lan")
    return routes(neighbours, entries, direct)


def routes(neighbours, entries, direct=None):
    if direct is None:
        direct = {}
    delegated = {}
    for row in neighbours:
        hw = mac(row.get("lladdr"))
        if hw and set(row.get("state", [])) & {
            "REACHABLE",
            "DELAY",
            "STALE",
            "PROBE",
            "PERMANENT",
        }:
            addr = ip.ip_address(row["dst"])
            if direct.setdefault(addr, hw) != hw:
                direct[addr] = None
    for route in entries:
        dst = route.get("dst")
        if not dst or dst == "default":
            continue
        net = ip.ip_network(dst)
        if net.version != 6 or net.prefixlen < 32 or net.is_link_local:
            continue
        # A more specific on-link or unresolved route blocks an enclosing delegation.
        via = ip.ip_address(route["gateway"]) if "gateway" in route else None
        hw = direct.get(via) if via and via.is_link_local else None
        # Group equal-length delegations by their masked address. Preserve
        # negative entries so a narrower conflict cannot fall through.
        networks = delegated.setdefault(int(net.netmask), {})
        base = int(net.network_address)
        if networks.setdefault(base, hw) != hw:
            networks[base] = None
    return direct, sorted(delegated.items(), reverse=True)


def owner_for(address, table):
    direct, prefixes = table
    if address in direct:
        return direct[address]
    if address.version == 6:
        value = int(address)
        for mask, networks in prefixes:
            base = value & mask
            if base in networks:
                return networks[base]
    return None


def sample(api, mode, pid, lan):
    # Reuse the installed DPDK verifier and load guards. Never start its
    # monitor, change firmware, arm PS/RX or contend for an active window.
    if mode == "monitor":
        record = api["current_sample"](pid, local=True)
        if not record or count(record["age_ms"]) > 3000:
            raise ValueError("no current monitor sample")
        return record["stats"]["ppe_delta"], record["client_bytes"]
    if mode != "normal" or not lan:
        raise ValueError("no local observation")
    load_at = time.monotonic()
    load = api["live_load"]()
    # Old DPDK scripts expect text. Newer ones accept the immutable kernel
    # dump directly and decode the same sample only on parser fallback.
    binary = api.get("PPE_BINARY_WINDOW") is True
    with open(api["PPE_WINDOW"], "rb" if binary else "r", encoding=None if binary else "ascii") as stream:
        fcntl.ioctl(stream, 0x5277)
        time.sleep(1)
        raw = stream.read(196609)
    split = {}
    report = api["ppe_window"](
        raw,
        load,
        lan,
        flow={"enabled": False, "rule_bank": ""},
        client_bytes=split,
        load_at=load_at,
        stopping=lambda: False,
    )
    return report, split


def hardware(report, split, before, after, lan):
    ms, npu, cpu, records, total, skipped, unknown, missed = (
        count(report[k])
        for k in (
            "ms",
            "npu",
            "cpu",
            "records",
            "total",
            "skipped",
            "unknown",
            "missed",
        )
    )
    if (
        not 0 < ms <= 5000
        or npu + cpu != records
        or records > 1024
        or len(split) > 1024
        or report["lan"] is not True
        or (report.get("cx0_disabled") and npu)
    ):
        raise ValueError("invalid PPE sample")
    clients = {}
    rest = total - skipped - unknown
    omitted = skipped + unknown
    # Index each LAN prefix length once. Multiple local addresses can
    # share a subnet, but none may be attributed to a client.
    local = {iface.ip for iface in lan}
    prefixes = {4: {}, 6: {}}
    for iface in lan:
        net = iface.network
        prefixes[net.version].setdefault(int(net.netmask), set()).add(int(net.network_address))
    for raw, pair in split.items():
        addr = ip.ip_address(raw)
        value = int(addr)
        up, down = map(count, pair)
        rest -= up + down
        owner = owner_for(addr, before)
        if (
            not owner
            or owner != owner_for(addr, after)
            or addr in local
            or not any((value & mask) in bases for mask, bases in prefixes[addr.version].items())
        ):
            omitted += up + down
            continue
        values = clients.setdefault(owner, [0, 0])
        values[0] += up
        values[1] += down
    if rest:
        raise ValueError("PPE totals disagree")
    return {
        "ms": ms,
        "npu": npu,
        "cpu": cpu,
        "total": total,
        "skipped": omitted,
        "missed": missed,
    }, clients


def observe(api):
    mode, pid = api["service"]()
    if mode not in ("monitor", "normal"):
        raise ValueError("no local observation")
    lan = addresses()
    if mode == "normal" and not lan:
        raise ValueError("no local observation")
    before = bindings()
    report, split = sample(api, mode, pid, lan)
    if api["service"]() != (mode, pid) or addresses() != lan:
        raise ValueError("topology changed")
    return hardware(report, split, before, bindings(), lan)


def boottime():
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000000


def snapshot(api):
    out = {"stamp": boottime()}
    traffic = {}
    counters = {}
    if api:
        with contextlib.suppress(*ERRORS):
            out["hardware"], counters = observe(api)
    with contextlib.suppress(*ERRORS):
        with TRAFFIC.open("rb") as stream:
            raw = stream.read(56001)
        if len(raw) <= 56000:
            out["traffic"], traffic = window(
                json.loads(raw), int(time.time()), boottime()
            )
    # Traffic has at most 49 owners. Hardware-only rows have zero sort
    # weight and follow them in insertion order, so they can be capped
    # before sorting without changing the reported set or its ties.
    truncated = False
    for owner, pair in counters.items():
        if owner not in traffic and len(traffic) >= 64:
            truncated = True
            out["hardware"]["skipped"] += sum(pair)
            continue
        traffic.setdefault(owner, {})["ppe"] = pair
    rows = sorted(
        traffic.items(),
        key=lambda pair: -(pair[1].get("up", 0) + pair[1].get("down", 0)),
    )
    out["devices"] = [dict(mac=hw, **data) for hw, data in rows]
    out["truncated"] = truncated
    return out


def cached():
    with contextlib.suppress(*ERRORS):
        with CACHE.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return {}
        result = json.loads(raw)
        age = boottime() - count(result.pop("stamp"))
        if not 0 <= age < 2 * INTERVAL * 1000:
            return {}
        result["age_ms"] = age
        if "traffic" in result and count(result["traffic"]["remaining"]) <= age:
            del result["traffic"]
            result["devices"] = [
                {"mac": r["mac"], "ppe": r["ppe"]}
                for r in result["devices"]
                if "ppe" in r
            ]
        return result
    return {}


def publish(data):
    with tempfile.NamedTemporaryFile(
        mode="w", dir=CACHE.parent, prefix=".uf-assist-", delete=False
    ) as stream:
        try:
            stream.write(json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False))
            stream.close()
            os.replace(stream.name, CACHE)
        except BaseException:
            Path(stream.name).unlink(missing_ok=True)
            raise


def stop(*_):
    raise SystemExit


def observation_api():
    # New installations expose an ELF rpcd entry point. Only import the
    # Python control helper, or the old script on a pre-migration image.
    for path in (DPDK, LEGACY_DPDK):
        try:
            with path.open("rb") as stream:
                if stream.readline(80).split()[:1] != [b"#!/usr/bin/python3"]:
                    return None
                # Read the already opened file in case a package upgrade
                # replaces the path between checking it and loading it.
                stream.seek(0)
                code = compile(stream.read(), str(path), "exec")
        except FileNotFoundError:
            continue
        except (OSError, ValueError, SyntaxError):
            return None
        api = {"__name__": "luci_dpdk_control", "__file__": str(path)}
        with contextlib.suppress(*ERRORS, SyntaxError):
            exec(code, api)
            if (all(callable(api.get(k)) for k in ("service", "current_sample", "live_load", "ppe_window"))
                    and isinstance(api.get("PPE_WINDOW"), str)):
                return api
        return None


def worker():
    signal.signal(signal.SIGTERM, stop)
    api = observation_api()
    try:
        while True:
            start = time.monotonic()
            publish(snapshot(api))
            time.sleep(max(1, INTERVAL - (time.monotonic() - start)))
    finally:
        CACHE.unlink(missing_ok=True)


if __name__ == "__main__":
    worker()
