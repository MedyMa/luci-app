"""UniFi Default opt-in for the three local radios. No automatic confirmation."""

import contextlib
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import direct_wifi as wifi
from agent import locked, run

PENDING = Path("/var/run/be14-native-pending.json")
MARKER = "be14_native"
TRIAL = "be14_native_trial"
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
            or row.get("be14_ucg_managed")
            or row.get("be14_ucg_mlo")
            or row.get("be14_ucg_scheduled")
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
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            result["vpn_state"] = json.loads(run([GATEWAY, "pair-status"]))
    if job := pending():
        result.update(
            remaining=max(0, math.ceil(job["expires"] - time.monotonic())), target=job["target"]
        )
    try:
        enabled, _, version = snapshot()
        result.update(available=True, enabled=enabled, revision=version)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        pass
    return result


def probe():
    """Only gateway counters are visible here. UCG source NAT hides client identity."""
    try:
        data = json.loads(run([GATEWAY, "verify-return"]))
        sample = data["sample"]
        fields = {"index", "v4_proxy", "v4_response"}
        if "v6_proxy" in sample:
            fields.update({"v6_proxy", "v6_response"})
        if (
            type(data["connected"]) is bool
            and set(sample) == fields
            and all(type(sample[k]) is int and sample[k] >= 0 for k in fields)
        ):
            return data
    except (KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    return {"error": "return_unavailable"}


def returning(start, state):
    sample = state.get("sample", {})
    return (
        state.get("connected")
        and sample.keys() == start.keys()
        and sample["index"] == start["index"]
        and all(sample[key] >= start[key] for key in start)
        and any(
            sample[family + "_proxy"] > start[family + "_proxy"]
            and sample[family + "_response"] > start[family + "_response"]
            for family in ("v4", "v6")
            if family + "_proxy" in start
        )
    )


def confirm(job):
    # The trial marker is part of the rpcd transaction. A normal rollback removes
    # it automatically. On power loss, S17 restores the original network at boot.
    sections = job["sections"]
    before = "lan" if job["target"] else "wan"
    rows = wifi.config_rows()
    trials = {name: row[TRIAL] for name, row in rows.items() if TRIAL in row}
    if trials != dict.fromkeys(sections, before):
        raise ValueError("trial changed")
    with tempfile.TemporaryDirectory() as savedir:
        uci = ["/sbin/uci", "-q", "-t", savedir]
        for name in sections:
            run(uci + ["delete", f"wireless.{name}.{TRIAL}"])
        if run(["/sbin/uci", "-q", "changes", "wireless"]).strip():
            raise ValueError("concurrent wireless edit")
        if time.monotonic() >= job["expires"]:
            raise ValueError("trial expired")
        wifi.ubus("uci", "confirm", job["session"])
        # Do not trigger another radio reload merely to remove our private options.
        try:
            run(uci + ["commit", "wireless"])
            if run(uci + ["changes", "wireless"]).strip():
                return False
        except (OSError, subprocess.SubprocessError):
            return False
    return True


def transaction(action, revision):
    with locked(blocking=False):
        job = pending()
        if action in ("confirm", "revert"):
            if not job or not secrets.compare_digest(job["token"], revision):
                return {"error": "expired"}
            if action == "confirm":
                if "baseline" in job and not returning(job["baseline"], probe()):
                    return {"error": "return_unverified"}
                enabled, sections, _ = snapshot()
                if (
                    enabled != job["target"]
                    or sections != job["sections"]
                    or time.monotonic() >= job["expires"]
                ):
                    return {"error": "wait"}
            session = job["session"]
            saved = True
            if action == "confirm":
                saved = confirm(job)
            else:
                wifi.ubus("uci", "rollback", session)
            PENDING.unlink(missing_ok=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wifi.ubus("session", "destroy", session)
            return {"saved": True} if saved else {"error": "trial_pending"}
        if job or wifi.progress(None).get("state") == "working":
            return {"error": "busy"}
        if (
            action not in ("on", "on-protected", "off")
            or run(["/sbin/uci", "-q", "changes", "wireless"]).strip()
        ):
            return {"error": "conflict"}
        enabled, sections, current = snapshot()
        target = action != "off"
        if target == enabled or current != revision or any(
            TRIAL in row for row in wifi.config_rows().values()
        ):
            return {"error": "conflict"}
        if action == "on-protected":
            state = probe()
            if not state.get("connected"):
                return {"error": "return_unavailable"}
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
                        values=(
                            {"network": "wan", MARKER: "lan", TRIAL: "lan"}
                            if target
                            else {"network": "lan", TRIAL: "wan"}
                        ),
                    ),
                )
                if not target:
                    wifi.ubus("uci", "delete", dict(params, option=MARKER))
            job = {
                "session": session,
                "token": token,
                "sections": sections,
                "target": target,
            }
            if action == "on-protected":
                # Re-read just before starting rollback protection. Reject a restarted tunnel.
                latest = probe()
                if (
                    not latest.get("connected")
                    or latest["sample"]["index"] != state["sample"]["index"]
                ):
                    raise ValueError("return tunnel changed")
                job["baseline"] = latest["sample"]
            if (
                snapshot() != (enabled, sections, current)
                or run(["/sbin/uci", "-q", "changes", "wireless"]).strip()
            ):
                raise ValueError("concurrent edit")
            # Publish a complete record immediately before rpcd starts its rollback timer.
            with tempfile.TemporaryDirectory(dir=PENDING.parent) as folder:
                staged = Path(folder, "pending")
                job["expires"] = time.monotonic() + TIMEOUT
                fd = os.open(staged, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as out:
                    json.dump(job, out)
                staged.replace(PENDING)
            wifi.ubus("uci", "apply", dict(session, rollback=True, timeout=TIMEOUT))
        except Exception:
            PENDING.unlink(missing_ok=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wifi.ubus("session", "destroy", session)
            raise
        remaining = max(0, math.ceil(job["expires"] - time.monotonic()))
        return {"token": token, "remaining": remaining, "target": target}


def change(action, value):
    if not isinstance(action, str) or not isinstance(value, str) or len(value) > 80:
        return {"error": "invalid"}
    if action == "probe":
        return probe()
    if action in ("server", "pair", "pair-dual", "unpair"):
        with locked(blocking=False):
            if pending():
                return {"error": "busy"}
            return json.loads(run([GATEWAY, action], input=value.encode()))
    try:
        return transaction(action, value)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return {"error": "wait" if action == "confirm" else "unavailable"}
