#!/usr/bin/python3 -IB
# SPDX-License-Identifier: GPL-2.0-or-later
"""Timed bridge, Wi-Fi and LAN recovery transactions owned by the router."""
import base64
import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import socket
import subprocess
import sys
import tempfile
import time

PENDING = Path("/etc/unifi-vlan.pending")
CONFIG = Path("/etc/config")
PACKAGES = ("wireless", "network", "vlan_bridge")
JOB = Path("/var/run/be14-vlan-apply.json")
NET = Path("/sys/class/net")
PORTS = ("ra0", "rai0", "rax0")
PROFILE = ("network", "bridge", "vid", "gateway", "passwall")
PREPARE = "/usr/libexec/vlan-bridge-prepare"
BRIDGE = "/usr/libexec/vlan-bridge"
INIT = "/etc/init.d/vlan-bridge"
ADAPTER = "/usr/lib/be14-ucg/luci-vlan-bridge.sh"
PROBE = "vlan-check"
TRANSIENT = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class Failure(Exception):
    def __init__(self, code, *, restored=False):
        super().__init__(code)
        self.restored = restored


RETRYABLE = (Failure,) + TRANSIENT


def run(*args, timeout=6):
    return subprocess.run(args, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def bus(obj, method, **data):
    return json.loads(run("/bin/ubus", "-t", "4", "call", obj, method,
                          json.dumps(data, separators=(",", ":"))) or b"{}")


def status():
    data = json.loads(run("/bin/sh", ADAPTER, "vlan_status"))
    if data.get("error") or not data.get("revision"):
        raise Failure("unavailable")
    return data


def profile(data):
    return [data[k] if k != "passwall" else str(int(data[k])) for k in PROFILE]


def clean():
    for config in ("network", "vlan_bridge", "wireless", "firewall", "dhcp"):
        if (Path("/var/run/uci", config).exists() and config in ("network", "vlan_bridge", "wireless")
                or run("uci", "-q", "changes", config).strip()):
            raise Failure("conflict")


def snapshot(packages, **session):
    # Compare ordered UCI sections, including list types and named identities.
    # Commit may regenerate anonymous section IDs or normalize whitespace.
    result = {}
    for pkg in packages:
        rows = bus("uci", "get", config=pkg, **session)["values"]
        result[pkg] = [(None if row.get(".anonymous") else key,
                        {k: v for k, v in row.items() if k not in (".name", ".index")})
                       for key, row in rows.items()]
    return result


def digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def durable(path, data):
    # Same-directory rename and fsync keep the previous file intact on ENOSPC.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(f.name, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f.name)
    sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def disarm():
    PENDING.unlink()
    sync_dir(PENDING.parent)


def arm(original, expected):
    # rpcd's rollback timer is volatile. Only changed packages go into this
    # root-only preimage. Never expose its contents through RPC or job logs.
    record = {}
    for pkg, rows in original.items():
        if expected[pkg] == rows:
            continue
        path = CONFIG / pkg
        if path.is_symlink() or not path.is_file():
            raise Failure("conflict")
        raw = path.read_bytes()
        record[pkg] = dict(before=digest(rows), after=digest(expected[pkg]),
                           checksum=hashlib.sha256(raw).hexdigest(), data=base64.b64encode(raw).decode())
    if not record:
        return False
    if PENDING.exists() or PENDING.is_symlink():
        raise Failure("busy")
    durable(PENDING, json.dumps(record).encode())
    return True


def interrupted(boot=False):
    # A backup can span two UCI commits. Each package must still be on
    # one side of our transaction. Never overwrite a newer manual edit.
    if not PENDING.exists():
        return
    meta = PENDING.lstat()
    if PENDING.is_symlink() or not PENDING.is_file() or meta.st_uid or meta.st_mode & 0o077:
        raise Failure("restore")
    record = json.loads(PENDING.read_bytes())
    if not isinstance(record, dict) or not record or not set(record).issubset(PACKAGES):
        raise Failure("restore")
    current = snapshot(record)
    restore = {}
    for pkg, row in record.items():
        stamp = digest(current[pkg])
        if stamp == row["before"]:
            continue
        if not boot or stamp != row["after"] or (CONFIG / pkg).is_symlink():
            raise Failure("restore")
        data = base64.b64decode(row["data"], validate=True)
        if hashlib.sha256(data).hexdigest() != row["checksum"]:
            raise Failure("restore")
        restore[pkg] = data
    for pkg, data in restore.items():
        durable(CONFIG / pkg, data)
    if restore and any(digest(rows) != record[k]["before"] for k, rows in snapshot(record).items()):
        raise Failure("restore")
    disarm()


def management():
    paths = json.loads(run("ip", "-j", "-4", "route", "show", "default"))
    routes = {(r.get("dev"), r.get("gateway"), r.get("metric", 0)) for r in paths}
    lan = json.loads(run("ip", "-j", "-4", "addr", "show", "dev", "br-lan"))
    ips = {a["local"] for r in lan for a in r.get("addr_info", []) if a.get("scope") == "global"}
    if (not routes or not ips or not (NET / "br-wan/brif/eth2").is_dir()
            or (NET / "eth2/carrier").read_text().strip() != "1"):
        raise Failure("management")
    return routes, ips, (NET / "br-wan/address").read_text()


def stage_bridge(sid, fields):
    # The shell generator validates a private copy, including ownership of
    # existing service options. It emits only its own set/delete operations.
    try:
        lines = run(PREPARE, *fields, "--plan", timeout=20).decode().splitlines()
    except subprocess.CalledProcessError as exc:
        raise Failure("rejected") from exc
    if not lines or not lines[0].startswith("device\t"):
        raise Failure("unavailable")
    _, dev, name = lines[0].split("\t")
    net, bridge, vid, _, _ = fields
    if name != bridge:
        raise Failure("conflict")
    config = bus("uci", "get", config="network", **sid)["values"]
    devices = [key for key, row in config.items() if row.get(".type") == "device"
               and row.get("name") == bridge]
    edits = {}
    for line in lines[1:]:
        op, target, value = line.split("\t")
        pkg, section, *option = target.split(".")
        if not ((pkg == "network" and section in (dev, net, net + "_6")) or
                (pkg == "vlan_bridge" and section == "policy")):
            raise Failure("conflict")
        item = edits.setdefault((pkg, section), {"set": {}, "delete": []})
        if not option:
            if op == "delete":
                item["remove"] = True
            elif value in ("interface", "device") and op in ("set", "add"):
                item["type"] = value
            else:
                raise Failure("conflict")
        elif op == "delete":
            item["delete"].append(option[0])
        elif op in ("set", "list"):
            item["set"][option[0]] = [value] if op == "list" else value
        else:
            raise Failure("conflict")

    for (pkg, section), edit in edits.items():
        params = dict(sid, config=pkg)
        if pkg == "network" and section == dev:
            if dev in (net, net + "_6"):
                raise Failure("conflict")
            if edit.get("type") == "device":
                if devices or edit["set"].get("ports") != ["br-wan." + vid]:
                    raise Failure("conflict")
                bus("uci", "add", type="device", values=edit["set"], **params)
                continue
            if len(devices) != 1:
                raise Failure("conflict")
            section = devices[0]
        if edit.get("remove"):
            bus("uci", "delete", section=section, **params)
            continue
        if edit.get("type"):
            if section not in config:
                bus("uci", "add", type="interface", name=section, values=edit["set"], **params)
                continue
            if config[section].get(".type") != "interface":
                raise Failure("conflict")
        for key in edit["delete"]:
            bus("uci", "delete", section=section, option=key, **params)
        if edit["set"]:
            bus("uci", "set", section=section, values=edit["set"], **params)


def lease():
    # udhcpc hook in a disposable network namespace, never the router's
    # default script. No DHCP-provided routes, search suffixes or files.
    if os.getenv("interface") != PROBE:
        return
    result = Path(os.environ["VLAN_CHECK_RESULT"])
    addr = ipaddress.IPv4Interface(os.environ["ip"] + "/" + os.environ["subnet"])
    gw = ipaddress.IPv4Address(os.environ["VLAN_CHECK_GW"])
    if (addr.network.prefixlen != 24 or gw not in addr.network or
            addr.ip in (gw, addr.network.network_address, addr.network.broadcast_address) or
            os.getenv("router", "").split()[:1] != [str(gw)]):
        return
    result.write_text("gateway")
    run("ip", "addr", "add", str(addr), "dev", PROBE)
    run("ip", "route", "add", "default", "via", str(gw), "dev", PROBE)
    run("ping", "-4", "-c", "1", "-W", "2", str(gw))
    result.write_text("dns")
    for server in os.getenv("dns", "").split()[:3]:
        try:
            ip = ipaddress.IPv4Address(server)
            if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(1.5)
                sock.connect((str(ip), 53))
                # Query the root NS set, without using the management resolver.
                query = os.urandom(2) + bytes.fromhex("010000010000000000000000020001")
                sock.send(query)
                reply = sock.recv(4096)
                if (len(reply) > 17 and reply[:2] == query[:2] and reply[2] & 0xfa == 0x80
                        and not reply[3] & 15 and reply[4:6] == b"\x00\x01" and reply[6:8] != b"\x00\x00"
                        and reply[12:17] == query[12:17]):
                    result.write_text("ok")
                    return
        except (OSError, ValueError):
            continue


def guest(directory, gateway):
    print("ready", flush=True)
    if sys.stdin.readline() != "probe\n":
        return
    run("ip", "link", "set", PROBE, "up")
    subprocess.run(["udhcpc", "-f", "-n", "-q", "-R", "-t", "3", "-T", "2",
                    "-i", PROBE, "-s", __file__], env=dict(os.environ,
                    VLAN_CHECK_RESULT=directory + "/result", VLAN_CHECK_GW=gateway),
                   stdout=subprocess.DEVNULL, timeout=16)


def probe(bridge, gateway):
    # Stable local MAC avoids consuming one more DHCP lease on every retry.
    identity = (NET / "eth2/address").read_text().strip() + "/" + bridge
    mac = "02:" + hashlib.sha256(("vlan-check/" + identity).encode()).digest()[:5].hex(":")
    with tempfile.TemporaryDirectory(dir="/var/run") as directory:
        path = Path(directory, "result")
        path.write_text("dhcp")
        with subprocess.Popen(["unshare", "--net", sys.executable, "-IB", __file__, "guest",
                               directory, gateway], start_new_session=True, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                if (not select.select([child.stdout], [], [], 4)[0] or child.stdout.readline() != "ready\n"
                        or os.readlink(f"/proc/{child.pid}/ns/net") == os.readlink("/proc/self/ns/net")):
                    raise Failure("probe")
                run("ip", "link", "add", "link", bridge, "name", PROBE, "netns", str(child.pid),
                    "address", mac, "type", "macvlan", "mode", "private")
                child.stdin.write("probe\n")
                child.stdin.flush()
                if child.wait(timeout=20):
                    raise Failure("probe")
            finally:
                if child.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, 9)
        result = path.read_text()
        if result != "ok":
            raise Failure(result if result in ("dhcp", "gateway", "dns") else "probe")


def ports():
    return {port: os.path.basename(os.readlink(NET / port / "master"))
            for port in PORTS if (NET / port / "master").is_symlink()}


def guard_bindings(net, bridge, original_ports):
    # Reloading netifd must not activate a pending WLAN edit or attach a
    # guest/STA to the VLAN as a side effect of the bridge-only operation.
    rows = bus("uci", "get", config="wireless")["values"]
    for radio in bus("network.wireless", "status").values():
        if radio.get("pending"):
            raise Failure("busy")
        for vif in radio.get("interfaces", []):
            if vif.get("ifname") not in PORTS:
                continue
            cfg = rows.get(vif.get("section"), {})
            live = vif.get("config", {})
            target = cfg.get("network")
            if isinstance(target, str):
                target = target.split()
            actual = live.get("network")
            if isinstance(actual, str):
                actual = actual.split()
            if (not cfg or (actual is not None and target != actual)
                    or cfg.get("ssid") != live.get("ssid")):
                raise Failure("conflict")
    attached = set()
    for section, row in rows.items():
        if row.get(".type") != "wifi-iface":
            continue
        names = row.get("network", [])
        if isinstance(names, str):
            names = names.split()
        if net not in names and net + "_6" not in names:
            continue
        dev = row.get("device", "")
        port = rows.get(dev, {}).get("phy")
        if (names != [net] or section != "default_" + dev or row.get("mode") != "ap"
                or original_ports.get(port) != bridge):
            raise Failure("conflict")
        attached.add(port)
    if attached != {p for p, master in original_ports.items() if master == bridge}:
        raise Failure("conflict")


def wireless(target, bridge):
    """Map actual primary netdevs back to named AP sections, never guess by SSID."""
    rows = bus("uci", "get", config="wireless")["values"]
    found = {}
    for dev, radio in bus("network.wireless", "status").items():
        for vif in radio.get("interfaces", []):
            port = vif.get("ifname")
            if port not in PORTS:
                continue
            section = vif.get("section", "")
            row = rows.get(section, {})
            networks = row.get("network")
            live = vif.get("config", {})
            if (not radio.get("up") or radio.get("pending") or radio.get("retry_setup_failed")
                    or radio.get("setup_failed") or port in found
                    or rows.get(dev, {}).get("type") != "mtwifi"
                    or rows[dev].get("phy") != port or row.get("device") != dev
                    or section != "default_" + dev or row.get(".anonymous")
                    or row.get("mode") != "ap" or live.get("mode") != "ap"
                    or any(row.get(k) for k in ("be14_direct", "be14_ucg_managed", "be14_ucg_mlo",
                                                "be14_ucg_scheduled", "be14_native", "be14_native_trial"))
                    or networks not in (target, [target]) or live.get("network") not in (None, target, [target])
                    or not row.get("ssid") or live.get("ssid") != row["ssid"]
                    or (NET / port / "brport/state").read_text().strip() != "3"
                    or bus("iwinfo", "info", device=port).get("ssid") != row.get("ssid")):
                raise Failure("wireless")
            found[port] = section
    if len(set(found.values())) != 3 or ports() != dict.fromkeys(PORTS, bridge):
        raise Failure("wireless")
    # A group may not be split between LAN and the new network.
    for section, row in rows.items():
        if section in found.values() or row.get(".type") != "wifi-iface":
            continue
        if row.get("mldgroup") not in (None, "", "0") or row.get("mlo") == "1":
            raise Failure("wireless")
    return found


def rebind(sid, aps, source, target):
    # Carry the scalar/list representation through both directions. No
    # SSID, encryption, key, guest, radio or controller settings are copied.
    rows = bus("uci", "get", config="wireless", **sid)["values"]
    for section in aps.values():
        old = rows[section]["network"]
        if old not in (source, [source]):
            raise Failure("conflict")
        bus("uci", "set", config="wireless", section=section, **sid,
            values={"network": [target] if isinstance(old, list) else target})


def check_lan():
    iface = present("lan")
    return (iface.get("up") and not iface.get("pending") and iface.get("ipv4-address")
            and iface.get("l3_device") == "br-lan" and iface.get("device") in (None, "br-lan"))


def stage_lan(sid, fields, aps, moving):
    net, bridge, vid, gw = fields[:4]
    network = bus("uci", "get", config="network", **sid)["values"]
    policy = bus("uci", "get", config="vlan_bridge", **sid)["values"]["policy"]
    if (policy.get("enabled") != "1" or network.get(net, {}).get("device") != bridge
            or network.get("lan", {}).get("device") != "br-lan"
            or sum(r.get(".type") == "device" and r.get("name") == bridge
                   for r in network.values()) != 1):
        raise Failure("conflict")
    # Reuse the generator's topology checks and managed DHCP/IPv6/MAC
    # inverse. This also supports older deployments without creation IDs.
    stage_bridge(sid, [net, bridge, vid, gw, "0"])
    rows = bus("uci", "get", config="network", **sid)["values"]
    dev = next(k for k, row in rows.items()
               if row.get(".type") == "device" and row.get("name") == bridge)
    if net + "_6" in rows or rows[net].get("proto") != "none":
        raise Failure("conflict")

    def created(section, kind, shape):
        token = policy.get("created_" + kind)
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", token):
            return False
        options = {k: v for k, v in rows[section].items() if not k.startswith(".")}
        return options == dict(shape, vlan_bridge_owner=token)

    # Keep manually created, replaced or extended objects. Do not delete
    # a bridge beneath a retained interface, route, zone or DHCP section.
    if moving:
        rebind(sid, aps, net, "lan")
    companion = {net + "_6", "@" + net + "_6"}
    refs = {net, "@" + net, bridge, "br-wan." + vid}
    # A manually enslaved port may not have a matching UCI section.
    members = NET / bridge / "brif"
    allowed = {"br-wan." + vid}
    if moving:
        allowed.update(PORTS)
    used = members.is_dir() and any(p.name not in allowed for p in members.iterdir())
    for pkg in ("network", "wireless", "dhcp", "firewall"):
        # Only wireless has staged edits here. The transaction session
        # intentionally has no access to firewall or DHCP.
        session = sid if pkg == "wireless" else {}
        configs = rows if pkg == "network" else bus("uci", "get", config=pkg, **session)["values"]
        for key, row in configs.items():
            if pkg == "network" and key in (net, dev):
                continue
            for opt in ("network", "interface", "device", "ifname", "ports", "in", "out",
                        "src", "dest", "master", "tunlink", "iif", "oif"):
                value = row.get(opt, [])
                names = value.split() if isinstance(value, str) else value
                if companion.intersection(names):
                    # The managed DHCPv6 companion cannot be safely retired.
                    raise Failure("conflict")
                if refs.intersection(names):
                    used = True
    removed = set()
    if (not used and rows[net].get(".type") == "interface" and not rows[net].get(".anonymous") and
            created(net, "network", dict(device=bridge, proto="none"))):
        bus("uci", "delete", **sid, config="network", section=net)
        removed.add("network")
        if rows[dev].get(".anonymous") and created(
                dev, "device", dict(name=bridge, type="bridge", ports=["br-wan." + vid])):
            bus("uci", "delete", **sid, config="network", section=dev)
            removed.add("device")
    for kind in removed:
        bus("uci", "delete", **sid, config="vlan_bridge", section="policy", option="created_" + kind)
    bus("uci", "set", **sid, config="vlan_bridge", section="policy", values={"enabled": "0", "passwall": "0"})
    return removed


def clients():
    return {row["mac"].lower() for port in PORTS
            for row in bus("iwinfo", "assoclist", device=port)["results"]}


def present(net):
    return next((entry for entry in bus("network.interface", "dump").get("interface", [])
                 if entry.get("interface") == net), {})


def check_bridge(fields):
    net, bridge, _, _, pw = fields
    iface = present(net)
    if (not iface.get("up") or iface.get("pending") or (iface.get("device") or iface.get("l3_device")) != bridge
            or iface.get("l3_device") not in (None, bridge)
            or iface.get("proto") != ("dhcp" if pw == "1" else "none")
            or (pw == "1" and not iface.get("ipv4-address"))):
        return False
    if pw == "1":
        service = bus("service", "list", name="vlan-bridge", verbose=True).get("vlan-bridge", {})
        if not any(v.get("running") and v.get("command") == [BRIDGE, "watch"]
                   for v in service.get("instances", {}).values()):
            return False
    live = status()
    return live.get("ready") and not live.get("fallback") and profile(live) == fields


def wait_for(seconds, check, reason):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if check():
                return
        except RETRYABLE:
            pass
        time.sleep(2)
    raise Failure(reason)


def verify_bridge(fields, original_ports, changes):
    net, bridge, _, gw, pw = fields
    # network changes already trigger netifd through rpcd. A profile saved by
    # the old generator may have no delta and no live interface at all.
    if changes:
        # procd coalesces config.change events before notifying services.
        time.sleep(2)
    iface = present(net)
    if not check_bridge(fields):
        if (not iface or iface.get("proto") != ("dhcp" if pw == "1" else "none")
                or (iface.get("device") or iface.get("l3_device")) != bridge):
            bus("network", "reload")
        if not present(net).get("up"):
            with contextlib.suppress(subprocess.CalledProcessError):
                bus("network.interface." + net, "up")
        # Also register the watch instance after an in-place package upgrade
        # where procd may not yet have the new vlan_bridge trigger.
        run(INIT, "reload", timeout=10)

    def ready():
        if check_bridge(fields):
            return True
        if (NET / bridge).is_dir():
            run(BRIDGE, "refresh", timeout=8)
        return False

    wait_for(38, ready, "policy" if pw == "1" else "bridge")
    probe(bridge, gw)
    if not check_bridge(fields) or ports() != original_ports:
        raise Failure("readback")


def verify_wifi(fields, aps, prior):
    net, bridge = fields[:2]

    def ready():
        return (ports() == dict.fromkeys(PORTS, bridge) and (not prior or prior.intersection(clients()))
                and wireless(net, bridge) == aps and check_bridge(fields))

    wait_for(195, ready, "wireless")
    probe(bridge, fields[3])
    if not ready():
        raise Failure("wireless")


def verify_lan(fields, aps, prior, removed):
    net, bridge = fields[:2]
    # The persistent policy is already disabled. Detach only VLAN hooks
    # and service addresses. Never stop PassWall or change the LAN zone.
    run(INIT, "reload", timeout=15)
    run(BRIDGE, "suspend", timeout=15)

    def ready():
        if not check_lan() or (prior and not prior.intersection(clients())):
            return False
        if wireless("lan", "br-lan") != aps:
            return False
        if any(Path("/var/run/vlan-bridge" + suffix).exists()
               for suffix in ("", ".policy", ".target", ".scope", ".rules")):
            return False
        if "device" in removed and (NET / bridge).exists():
            return False
        iface = present(net)
        if ("network" in removed and iface) or present(net + "_6"):
            return False
        if iface and (iface.get("pending") or iface.get("proto") != "none"):
            return False
        live = status()
        return not live["enabled"] and not live["passwall"] and not live["ap_ports"]

    wait_for(195, ready, "wireless")


def apply(job):
    restore = job["action"] == "vlan_restore"
    switch = job["action"] == "vlan_switch"
    radio = switch or restore
    interrupted()
    old = status()
    if old["revision"] != job["revision"]:
        raise Failure("conflict")
    clean()
    base = management()
    original_ports = ports()
    if radio:
        if not old["enabled"] or not check_lan():
            raise Failure("management")
        if switch and (not old.get("ready") or old.get("fallback") or old["ap_ports"] != 0):
            raise Failure("conflict")
        fields = profile(old)
        if restore:
            guard_bindings(fields[0], fields[1], original_ports)
        # A prepared but unused bridge can also be retired without
        # restarting the radios. No live VLAN policy is required to exit.
        moving = restore and old["ap_ports"] == len(PORTS)
        source = tuple(fields[:2]) if moving else ("lan", "br-lan")
        aps = wireless(*source)
        prior = clients() if switch or moving else set()
        state = Path("/etc/mtwifi-cfg/mlo-groups.json")
        # mtwifi_mlo persists a network signature for every managed member.
        # A direct UCI rebind would invalidate its restore journal.
        if state.exists() and json.loads(state.read_text())["groups"] not in ([], {}):
            raise Failure("mlo")
        if switch and not check_bridge(fields):
            raise Failure("policy")
        packages = PACKAGES if restore else ("wireless",)
    else:
        fields = [job[k] for k in PROFILE]
        # An active SSID must never be silently moved to a different trunk.
        if old["enabled"] and old["ap_ports"] and profile(old)[:3] != fields[:3]:
            raise Failure("conflict")
        guard_bindings(fields[0], fields[1], original_ports)
        packages = ("network", "vlan_bridge")
    net = fields[0]
    before = present(net)
    # A VLAN DHCP client may be waiting indefinitely for an upstream
    # lease. Exiting the VLAN requires a working LAN, not a VLAN lease.
    if before.get("pending") and not restore:
        raise Failure("busy")
    if before and (before.get("dynamic") or before.get("device") not in (None, fields[1])):
        raise Failure("conflict")
    was_up = bool(before.get("up"))
    was_stopped = Path("/var/run/vlan-bridge.stopped").exists()
    original = snapshot(packages)
    sid = {"ubus_rpc_session": bus("session", "create", timeout=360)["ubus_rpc_session"]}
    armed = journal = False
    started = False
    try:
        bus("session", "grant", **sid, scope="uci",
            objects=[[pkg, mode] for pkg in packages for mode in ("read", "write")])
        if radio:
            if wireless(*source) != aps:
                raise Failure("conflict")
            if restore:
                removed = stage_lan(sid, fields, aps, moving)
            else:
                rebind(sid, aps, "lan", net)
        else:
            stage_bridge(sid, fields)
        changes = bus("uci", "changes", **sid)["changes"]
        if not set(changes).issubset(packages) or (switch and not changes.get("wireless")):
            raise Failure("conflict")
        if restore and (not changes.get("vlan_bridge") or (moving and not changes.get("wireless"))):
            raise Failure("conflict")
        expected = snapshot(packages, **sid)
        clean()
        if status()["revision"] != old["revision"] or management() != base or ports() != original_ports:
            raise Failure("conflict")
        if any(changes.values()):
            journal = arm(original, expected)
            if status()["revision"] != old["revision"] or snapshot(packages) != original:
                raise Failure("conflict")
            armed = True
            try:
                bus("uci", "apply", **sid, rollback=True, timeout=260 if radio else 130)
            except subprocess.CalledProcessError as exc:
                if snapshot(packages) == original and expected != original:
                    armed = False
                    raise Failure("busy") from exc
                raise
        started = True
        if snapshot(packages) != expected:
            raise Failure("readback")
        if restore:
            verify_lan(fields, aps, prior, removed)
        elif switch:
            verify_wifi(fields, aps, prior)
        else:
            verify_bridge(fields, original_ports, changes)
        if management() != base or (not restore and not check_bridge(fields)):
            raise Failure("readback")
        current = status()
        clean()
        if snapshot(packages) != expected:
            raise Failure("readback")
        if restore:
            if (current["enabled"] or current["passwall"] or current["ap_ports"]
                    or not check_lan() or wireless("lan", "br-lan") != aps):
                raise Failure("readback")
        elif (not current["ready"] or profile(current) != fields
              or (switch and current["ap_ports"] != len(PORTS))
              or (not switch and ports() != original_ports)):
            raise Failure("readback")
        if armed:
            bus("uci", "confirm", **sid)
            armed = False
        if journal:
            disarm()
            journal = False
        return current["revision"], current["ap_ports"]
    except Exception as problem:
        if not armed and not started:
            if journal:
                disarm()
            raise
        try:
            if armed:
                # The independent timeout may have rolled back already.
                # Only the configuration and runtime checks establish that.
                with contextlib.suppress(subprocess.SubprocessError):
                    bus("uci", "rollback", **sid)
            if snapshot(packages) != original:
                raise Failure("restore")
            if journal:
                disarm()
            # Allow procd's config.change handlers to consume the restore.
            time.sleep(2)
            if not switch:
                if not was_up and not before.get("pending") and present(net):
                    with contextlib.suppress(subprocess.CalledProcessError):
                        bus("network.interface." + net, "down")
                run(INIT, "stop" if was_stopped else "reload", timeout=10)

            def restored():
                iface = present(net)
                if before.get("pending"):
                    if not (iface.get("pending") or iface.get("up")) or iface.get("proto") != before.get("proto"):
                        return False
                elif iface.get("pending") or bool(iface.get("up")) != was_up:
                    return False
                if was_up and any(iface.get(k) != before.get(k) for k in ("device", "proto", "l3_device")):
                    return False
                if radio and wireless(*source) != aps:
                    return False
                previous = status()
                if old["ready"] and not previous["ready"]:
                    run(BRIDGE, "refresh", timeout=8)
                    return False
                return (previous["enabled"] == old["enabled"] and profile(previous) == profile(old)
                        and ports() == original_ports
                        and management() == base and snapshot(packages) == original)

            wait_for(195 if radio else 30, restored, "restore")
        except Exception as exc:
            raise Failure("restore") from exc
        raise Failure(str(problem) if isinstance(problem, Failure) else "readback", restored=True) from problem
    finally:
        with contextlib.suppress(*TRANSIENT):
            bus("session", "destroy", **sid)


def record(job, state, **result):
    # No wireless keys, addresses or config files are stored in the job log.
    with tempfile.NamedTemporaryFile(mode="w", dir=JOB.parent, delete=False) as out:
        json.dump(dict(request=job["request"], action=job["action"], state=state,
                       at=time.monotonic(), **result), out)
    os.replace(out.name, JOB)


def last():
    try:
        return json.loads(JOB.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def worker(job, lockfd):
    try:
        # Share the provisioning lock with direct Wi-Fi and controller writes.
        with open("/var/run/be14-ucg.lock", "a") as control:
            fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with open("/var/lock/mtwifi-mlo-manager.lock", "a") as mlo:
                fcntl.lockf(mlo, fcntl.LOCK_EX | fcntl.LOCK_NB)
                revision, count = apply(job)
        record(job, "done", revision=revision, ap_ports=count)
    except BlockingIOError:
        record(job, "failed", error="busy")
    except Failure as exc:
        record(job, "failed", error=str(exc), restored=exc.restored)
    except Exception:
        record(job, "failed", error="unavailable")
    finally:
        os.close(lockfd)


def rpc(action, args):
    os.umask(0o077)
    if not isinstance(args, dict) or not all(isinstance(v, str) and len(v) <= 128 and "\0" not in v
                                              for v in args.values()):
        return {"error": "invalid"}
    token = args.get("request", "")
    if not re.fullmatch("[0-9a-f]{24}", token):
        return {"error": "invalid"}
    if action == "vlan_progress":
        item = last()
        if token != item.get("request"):
            return {"error": "unconfirmed"}
        limit = 510 if item.get("action") in ("vlan_restore", "vlan_switch") else 190
        if item["state"] == "working" and time.monotonic() - item["at"] > limit:
            return {"error": "unconfirmed"}
        return item
    if not re.fullmatch("[0-9a-f]{64}", args.get("revision", "")):
        return {"error": "invalid"}
    with open("/var/lock/vlan-bridge-rpc.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        item = last()
        if item.get("request") == token:
            return {"error": "conflict"}
        job = dict(request=token, action=action, revision=args["revision"])
        if action == "vlan_switch":
            # Only a recent successful apply may offer this exact switch.
            if (item.get("state") != "done" or item.get("action") != "vlan_apply"
                    or item.get("request") != args.get("previous") or item.get("ap_ports") != 0
                    or item.get("revision") != job["revision"] or time.monotonic() - item["at"] > 300):
                return {"error": "conflict"}
        elif action == "vlan_restore":
            if set(args) - {"revision", "request", "ubus_rpc_session"}:
                return {"error": "invalid"}
        elif action == "vlan_apply" and all(args.get(k) for k in PROFILE):
            job.update({k: args[k] for k in PROFILE})
        else:
            return {"error": "invalid"}
        record(job, "working")
        try:
            fd = lock.fileno()
            # Inherit the advisory lock across rpcd's return, never its pipes.
            subprocess.Popen([sys.executable, "-IB", __file__, "worker", str(fd), json.dumps(job)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(fd,))
        except OSError:
            record(job, "failed", error="unavailable")
            raise
    return {"state": "working"}


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["recover"]:
        try:
            with open("/var/lock/vlan-bridge-rpc.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                clean()
                interrupted(boot=True)
        except Exception:
            sys.exit(1)
    elif sys.argv[1] == "worker":
        worker(json.loads(sys.argv[3]), int(sys.argv[2]))
    elif sys.argv[1] == "guest":
        guest(sys.argv[2], sys.argv[3])
    elif sys.argv[1] in ("bound", "renew"):
        lease()
