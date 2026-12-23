"""UniFi Default opt-in for the three local radios. No automatic confirmation."""

import contextlib
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import direct_wifi as wifi
from agent import locked, run

PENDING = Path("/var/run/be14-native-pending.json")
MARKER = "be14_native"
DEVICES = {"ra0", "rai0", "rax0"}
TIMEOUT = 100
GATEWAY = "/usr/sbin/be14-gateway"
FORWARD = "/usr/sbin/be14-forward"


def pending():
    if not PENDING.exists():
        return None
    data = json.loads(PENDING.read_text())
    if data["expires"] <= time.monotonic():
        return None
    return data


def snapshot():
    topology = wifi.topology()
    if (
        topology["issue"]
        or topology["network"] != "wan"
        or topology["bridge"] != "br-wan"
        or topology["gateway"] != "192.168.1.1"
    ):
        raise ValueError("topology")
    rows = wifi.config_rows()
    active = [
        v
        for d in wifi.ubus("network.wireless", "status").values()
        for v in d.get("interfaces", [])
        if v.get("ifname") in DEVICES
    ]
    ports = {a["ifname"]: a for a in topology["aps"] if a["ifname"] in DEVICES}
    sections = {v["section"]: v["ifname"] for v in active}
    if (
        len(active) != 3
        or len(sections) != 3
        or len([a for a in topology["aps"] if a["ifname"] in DEVICES]) != 3
        or set(sections.values()) != DEVICES
        or set(ports) != DEVICES
    ):
        raise ValueError("radios")
    cfg = wifi.ubus("uci", "get", {"config": "be14_ucg", "section": "main"})["values"]
    assigned = cfg.get("section", [])
    if isinstance(assigned, str):
        assigned = assigned.split()
    if (
        cfg.get("auto_provision", "0") not in ("0", "off", "false")
        or set(assigned) & set(sections)
        or cfg.get("management_network") != "wan"
    ):
        raise ValueError("managed")
    states = set()
    for name, dev in sections.items():
        row = rows[name]
        if (
            not re.fullmatch(r"default_MT799[0-9]_\d+(?:_\d+)?", name)
            or (row.get(".type"), row.get("mode")) != ("wifi-iface", "ap")
            or row.get("be14_direct")
        ):
            raise ValueError("not a local radio")
        port = ports[dev]
        if (row.get("network"), row.get(MARKER), port["bridge"], port["direct"]) == (
            "lan",
            None,
            "br-lan",
            False,
        ):
            states.add(False)
        elif (row.get("network"), row.get(MARKER), port["bridge"], port["direct"]) == (
            "wan",
            "lan",
            "br-wan",
            True,
        ):
            states.add(True)
        else:
            raise ValueError("unexpected network")
    if len(states) != 1:
        raise ValueError("mixed")
    return (
        states.pop(),
        sorted(sections),
        wifi.revision([{"section": k, "dev": v} for k, v in sections.items()]),
    )


def describe():
    result = {"available": False, "vpn": Path(GATEWAY).is_file()}
    if result["vpn"]:
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            result["hardware"] = json.loads(run([FORWARD, "status"]))
            result["vpn_state"] = json.loads(run([GATEWAY, "pair-status"]))
    if job := pending():
        result.update(remaining=max(1, int(job["expires"] - time.monotonic())), target=job["target"])
    try:
        enabled, _, version = snapshot()
        result.update(available=True, enabled=enabled, revision=version)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        pass
    return result


def transaction(action, revision):
    with locked(blocking=False):
        job = pending()
        if action in ("confirm", "revert"):
            if not job or not secrets.compare_digest(job["token"], revision):
                return {"error": "expired"}
            if action == "confirm":
                enabled, sections, _ = snapshot()
                if (
                    enabled != job["target"]
                    or sections != job["sections"]
                    or time.monotonic() >= job["expires"]
                ):
                    return {"error": "wait"}
            session = job["session"]
            wifi.ubus("uci", "confirm" if action == "confirm" else "rollback", session)
            PENDING.unlink(missing_ok=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wifi.ubus("session", "destroy", session)
            return {"saved": True}
        if job or wifi.progress(None).get("state") == "working":
            return {"error": "busy"}
        if action not in ("on", "off") or run(["/sbin/uci", "-q", "changes", "wireless"]).strip():
            return {"error": "conflict"}
        enabled, sections, current = snapshot()
        target = action == "on"
        if target == enabled or current != revision:
            return {"error": "conflict"}
        session = {
            "ubus_rpc_session": wifi.ubus("session", "create", {"timeout": TIMEOUT + 50})[
                "ubus_rpc_session"
            ]
        }
        token = secrets.token_hex(16)
        try:
            wifi.ubus(
                "session",
                "grant",
                dict(session, scope="uci", objects=[["wireless", "read"], ["wireless", "write"]]),
            )
            for name in sections:
                params = dict(session, config="wireless", section=name)
                wifi.ubus(
                    "uci",
                    "set",
                    dict(
                        params,
                        values=({"network": "wan", MARKER: "lan"} if target else {"network": "lan"}),
                    ),
                )
                if not target:
                    wifi.ubus("uci", "delete", dict(params, option=MARKER))
            if (
                snapshot() != (enabled, sections, current)
                or run(["/sbin/uci", "-q", "changes", "wireless"]).strip()
            ):
                raise ValueError("concurrent edit")
            # rpcd owns the rollback timer even if LuCI goes offline.
            job = {
                "session": session,
                "token": token,
                "sections": sections,
                "target": target,
                "expires": time.monotonic() + TIMEOUT,
            }
            with os.fdopen(
                os.open(PENDING, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w"
            ) as out:
                json.dump(job, out)
            wifi.ubus("uci", "apply", dict(session, rollback=True, timeout=TIMEOUT))
        except Exception:
            PENDING.unlink(missing_ok=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wifi.ubus("session", "destroy", session)
            raise
        return {"token": token, "remaining": TIMEOUT, "target": target}


def change(action, value):
    if not isinstance(action, str) or not isinstance(value, str) or len(value) > 80:
        return {"error": "invalid"}
    if action in ("server", "pair", "unpair"):
        with locked(blocking=False):
            if pending():
                return {"error": "busy"}
            return json.loads(run([GATEWAY, action], input=value.encode()))
    try:
        return transaction(action, value)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return {"error": "wait" if action == "confirm" else "unavailable"}
