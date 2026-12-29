#!/usr/bin/python3 -IB
# SPDX-License-Identifier: GPL-2.0-or-later
"""Two independent, timed rpcd transactions. No browser-held rollback timer."""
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


def apply(job):
    switch = job["action"] == "vlan_switch"
    old = status()
    if old["revision"] != job["revision"]:
        raise Failure("conflict")
    clean()
    base = management()
    original_ports = ports()
    if switch:
        if not old.get("ready") or old.get("fallback") or old.get("ap_ports") != 0:
            raise Failure("conflict")
        fields = profile(old)
        aps = wireless("lan", "br-lan")
        prior = clients()
        state = Path("/etc/mtwifi-cfg/mlo-groups.json")
        # mtwifi_mlo persists a network signature for every managed member.
        # A direct UCI rebind would invalidate its restore journal.
        if state.exists() and json.loads(state.read_text())["groups"] not in ([], {}):
            raise Failure("mlo")
        if not check_bridge(fields):
            raise Failure("policy")
        packages = ("wireless",)
    else:
        fields = [job[k] for k in PROFILE]
        # An active SSID must never be silently moved to a different trunk.
        if old["enabled"] and old["ap_ports"] and profile(old)[:3] != fields[:3]:
            raise Failure("conflict")
        guard_bindings(fields[0], fields[1], original_ports)
        packages = ("network", "vlan_bridge")
    net = fields[0]
    before = present(net)
    if before.get("pending"):
        raise Failure("busy")
    if before and (before.get("dynamic") or before.get("device") not in (None, fields[1])):
        raise Failure("conflict")
    was_up = bool(before.get("up"))
    was_stopped = Path("/var/run/vlan-bridge.stopped").exists()
    original = snapshot(packages)
    sid = {"ubus_rpc_session": bus("session", "create", timeout=360)["ubus_rpc_session"]}
    armed = False
    started = False
    try:
        bus("session", "grant", **sid, scope="uci",
            objects=[[pkg, mode] for pkg in packages for mode in ("read", "write")])
        if switch:
            if wireless("lan", "br-lan") != aps:
                raise Failure("conflict")
            for section in aps.values():
                bus("uci", "set", **sid, config="wireless", section=section, values={"network": net})
        else:
            stage_bridge(sid, fields)
        changes = bus("uci", "changes", **sid)["changes"]
        if not set(changes).issubset(packages) or (switch and not changes.get("wireless")):
            raise Failure("conflict")
        expected = snapshot(packages, **sid)
        clean()
        if status()["revision"] != old["revision"] or management() != base or ports() != original_ports:
            raise Failure("conflict")
        if any(changes.values()):
            armed = True
            try:
                bus("uci", "apply", **sid, rollback=True, timeout=260 if switch else 130)
            except subprocess.CalledProcessError as exc:
                if snapshot(packages) == original and expected != original:
                    armed = False
                    raise Failure("busy") from exc
                raise
        started = True
        if snapshot(packages) != expected:
            raise Failure("readback")
        if switch:
            verify_wifi(fields, aps, prior)
        else:
            verify_bridge(fields, original_ports, changes)
        if management() != base or not check_bridge(fields):
            raise Failure("readback")
        current = status()
        clean()
        if (not current["ready"] or profile(current) != fields or snapshot(packages) != expected
                or (switch and current["ap_ports"] != len(PORTS))
                or (not switch and ports() != original_ports)):
            raise Failure("readback")
        if armed:
            bus("uci", "confirm", **sid)
            armed = False
        return current["revision"], current["ap_ports"]
    except Exception as problem:
        if not armed and not started:
            raise
        try:
            if armed:
                bus("uci", "rollback", **sid)
            if snapshot(packages) != original:
                raise Failure("restore")
            # Allow procd's config.change handlers to consume the restore.
            time.sleep(2)
            if not switch:
                if not was_up and present(net):
                    with contextlib.suppress(subprocess.CalledProcessError):
                        bus("network.interface." + net, "down")
                run(INIT, "stop" if was_stopped else "reload", timeout=10)

            def restored():
                iface = present(net)
                if iface.get("pending") or bool(iface.get("up")) != was_up:
                    return False
                if was_up and any(iface.get(k) != before.get(k) for k in ("device", "proto", "l3_device")):
                    return False
                if switch and wireless("lan", "br-lan") != aps:
                    return False
                previous = status()
                if old["ready"] and not previous["ready"]:
                    run(BRIDGE, "refresh", timeout=8)
                    return False
                return (previous["enabled"] == old["enabled"] and profile(previous) == profile(old)
                        and ports() == original_ports
                        and management() == base and snapshot(packages) == original)

            wait_for(90 if switch else 30, restored, "restore")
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
        if item["state"] == "working" and time.monotonic() - item["at"] > 365:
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
    if sys.argv[1] == "worker":
        worker(json.loads(sys.argv[3]), int(sys.argv[2]))
    elif sys.argv[1] == "guest":
        guest(sys.argv[2], sys.argv[3])
    elif sys.argv[1] in ("bound", "renew"):
        lease()
