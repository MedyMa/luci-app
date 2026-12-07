"""Resolve Wi-Fi link identities on bridges whose DHCP server is upstream."""
import ipaddress
import json
import os
import re
import subprocess
import time
from pathlib import Path

CACHE = Path("/var/run/unifi-station-hints.json")
MAC = r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}"
ASSOCIATION = re.compile(r"bss_mngr_event_add_sta\(\).*? mac=(" + MAC +
                         r"),\s*mld\(sta_idx=\d+,\s*addr=(" + MAC + r")\)")
ZERO = "00:00:00:00:00:00"


def current():
    try:
        data = json.loads(CACHE.read_text())
        return {key: item for key, item in data.items() if item["expires"] > time.monotonic()}
    except (OSError, ValueError, KeyError):
        return {}


def output(*args, timeout=5):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, text=True, errors="replace").stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def refresh(owners):
    # The kernel records both addresses at association. Retain the identity while
    # the station is active even after that record rotates out of the ring.
    previous = current()
    for link in list(owners):
        if link.upper() in previous:
            continue
        del owners[link]
    for link, owner in ASSOCIATION.findall(output("dmesg").lower()):
        owners[link] = owner
    ports = {}
    for line in output("bridge", "fdb", "show").splitlines():
        fields = line.lower().split()
        if len(fields) >= 5 and fields[1] == "dev" and "master" in fields and "permanent" not in fields:
            index = fields.index("master") + 1
            if index < len(fields) and re.fullmatch(r"ra[ixe]?\d+", fields[2]):
                ports.setdefault(fields[0], set()).add(fields[index])
    hints = {}
    bridges = {}
    for owner in set(owners.values()):
        candidates = ports.get(owner, set())
        if owner == ZERO or len(candidates) != 1:
            continue
        bridge = next(iter(candidates))
        if bridge not in bridges:
            addrs = output("ip", "-4", "-o", "addr", "show", "dev", bridge)
            bridges[bridge] = [ipaddress.ip_interface(a).network for a in re.findall(r" inet (\S+)", addrs)]
        links = [link.upper() for link, addr in owners.items() if addr == owner and addr != link]
        old = next((previous[k] for k in links if k in previous and previous[k]["source_mac"] == owner.upper()
                    and previous[k]["bridge"] == bridge), None)
        hint = old
        if not old or old["expires"] - time.monotonic() < 300:
            # One IPv4 header, no payload retention and no promiscuous mode.
            packet = output("timeout", "3", "tcpdump", "-p", "-nn", "-q", "-l", "-i", bridge,
                            "-c", "1", "ip and ether src " + owner)
            match = re.search(r"\bIP (\d+\.\d+\.\d+\.\d+)(?:\.\d+)? >", packet)
            if match and any(ipaddress.ip_address(match[1]) in net for net in bridges[bridge]):
                hint = dict(source_mac=owner.upper(), bridge=bridge, ipaddrs=[match[1]],
                            expires=int(time.monotonic()) + 600)
        for link in links:
            hints[link] = hint or dict(source_mac=owner.upper(), bridge=bridge,
                                       expires=int(time.monotonic()) + 120)
    tmp = CACHE.with_suffix(".new")
    tmp.write_text(json.dumps(hints))
    os.replace(tmp, CACHE)


if __name__ == "__main__":
    owners = {}
    while True:
        refresh(owners)
        time.sleep(60)
