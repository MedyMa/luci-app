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
CHECK_TTL = 180
REQUIRED = {"index", "v4_proxy", "v4_response"}
GATEWAY = "/usr/sbin/be14-gateway"
FORWARD = "/usr/sbin/be14-forward"


def pending(include_result=False):
    if not PENDING.exists():
        return None
    data = json.loads(PENDING.read_text())
    if data["expires"] <= time.monotonic() or ("result" in data and not include_result):
        return None
    return data


def publish(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        staged = Path(folder, "pending")
        fd = os.open(staged, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(data, out)
        staged.replace(path)


def return_configured():
    # A legacy or stale UI must not turn a paired return into an unchecked switch.
    if not Path(GATEWAY).is_file():
        return False
    return json.loads(run([GATEWAY, "pair-status"])).get("paired") is not False


def check_trial(rows, job):
    before = "lan" if job["target"] else "wan"
    trials = {name: row[TRIAL] for name, row in rows.items() if TRIAL in row}
    if trials != dict.fromkeys(job["sections"], before):
        raise ValueError("trial changed")


def snapshot(job=None):
    topology = wifi.topology()
    if (
        topology["issue"]
        or topology["network"] != "wan"
        or topology["bridge"] != "br-wan"
        or topology["gateway"] != "192.168.1.1"
    ):
        raise ValueError("topology")
    rows = wifi.config_rows()
    if job is not None:
        check_trial(rows, job)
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
        if (
            type(data["connected"]) is bool
            and isinstance(sample, dict)
            and all(type(sample[k]) is int and sample[k] >= 0 for k in REQUIRED)
            and sample["index"] > 0
        ):
            fields = REQUIRED
            optional = {"v6_proxy", "v6_response"}
            if all(type(sample.get(k)) is int and sample[k] >= 0 for k in optional):
                fields = REQUIRED | optional
            counters = {k: sample[k] for k in fields}
            if re.fullmatch(r"[a-f0-9]{64}", data.get("pair_id", "")):
                counters["pair_id"] = data["pair_id"]
            return {"connected": data["connected"], "sample": counters}
    except (KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    return {"error": "return_unavailable"}


def return_error(start, state):
    sample = state.get("sample", {})
    if not state.get("connected"):
        return "return_unavailable"
    # IPv6 is independent evidence. It may appear, disappear or reset while
    # IPv4 remains usable on the same interface.
    if not REQUIRED.issubset(sample) or not REQUIRED.issubset(start):
        return "return_unavailable"
    if start.get("pair_id") != sample.get("pair_id"):
        return "return_reset"
    if sample["index"] != start["index"] or any(sample[k] < start[k] for k in REQUIRED):
        return "return_reset"
    # Counter growth is diagnostic only. An idle or one-way sample does not
    # invalidate a connected tunnel or prove that a client's policy works.
    return None


def check_window(path, window, state, rejoining=False):
    # Once a reset has been observed, later traffic must not make the same
    # ticket valid again. Keep the trial record available for rollback.
    if window.get("invalid"):
        return "return_reset"
    error = return_error(window.get("seen", window["baseline"]), state)
    if error == "return_reset":
        # A radio reload can restart procd's gateway. Only a new handshake
        # with the same key pair may start a fresh post-switch sample window.
        identity = window["baseline"].get("pair_id")
        if rejoining and identity and identity == state["sample"].get("pair_id"):
            window.pop("seen", None)
            window.pop("reconnected", None)
            return None
        window["invalid"] = True
        publish(path, window)
    return error


def confirm(job):
    # The trial marker is part of the rpcd transaction. A normal rollback removes
    # it automatically. On power loss, S17 restores the original network at boot.
    check_trial(wifi.config_rows(), job)
    with tempfile.TemporaryDirectory() as savedir:
        uci = ["/sbin/uci", "-q", "-t", savedir]
        for name in job["sections"]:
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
        if action == "result":
            # A Wi-Fi reconnect can lose the reply after rpcd has already confirmed.
            # Only return the outcome of this exact trial, never infer it from the bridge.
            record = pending(include_result=True)
            if not record or not secrets.compare_digest(record["token"], revision):
                return {"error": "expired"}
            return record.get("result", {"pending": True})
        job = pending()
        enable_dual = action == "confirm-dual"
        if enable_dual:
            action = "confirm"
        if action in ("confirm", "revert", "reconnected"):
            if not job or not secrets.compare_digest(job["token"], revision):
                return {"error": "expired"}
            if enable_dual and not job.get("baseline", {}).get("pair_id"):
                return {"error": "conflict"}
            if action != "revert":
                enabled, sections, _ = snapshot(job)
                if (
                    enabled != job["target"]
                    or sections != job["sections"]
                    or time.monotonic() >= job["expires"]
                ):
                    return {"error": "wait"}
                if action == "reconnected":
                    if "baseline" not in job:
                        return {"ready": True}
                    if job["baseline"].get("pair_id") and not job.get("resumed"):
                        # Request recovery once per switch, never on each status poll.
                        try:
                            run([GATEWAY, "resume-return"])
                        except (OSError, subprocess.SubprocessError):
                            return {"error": "return_unavailable"}
                        job["resumed"] = True
                        publish(PENDING, job)
                    state = probe()
                    if error := check_window(PENDING, job, state, rejoining=True):
                        return {"error": error}
                    if time.monotonic() >= job["expires"]:
                        return {"error": "expired"}
                    # Discard all evidence from before the radios joined br-wan.
                    # A lost RPC reply must not move this baseline a second time.
                    if not job.get("reconnected"):
                        job.update(baseline=state["sample"], reconnected=True)
                        publish(PENDING, job)
                    return {"ready": True, "baseline": job["baseline"]}
                if "baseline" in job:
                    if not job.get("reconnected"):
                        return {"error": "wait"}
                    state = probe()
                    if error := check_window(PENDING, job, state, rejoining=True):
                        return {"error": error}
                    if not job.get("reconnected"):
                        return {"error": "wait"}
                elif enabled and return_configured():
                    return {"error": "protected_required"}
            session = job["session"]
            saved = True
            if action == "confirm":
                try:
                    saved = confirm(job)
                except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
                    return {"error": "confirm_failed"}
            else:
                wifi.ubus("uci", "rollback", session)
            result = {"saved": True} if saved else {"error": "trial_pending"}
            if saved and enable_dual:
                # Do not persist the IPv6 preference on rollback or a failed
                # Wi-Fi commit. A failed optional upgrade must not undo IPv4.
                try:
                    run([GATEWAY, "enable-dual"], input=job["baseline"]["pair_id"].encode())
                except (OSError, subprocess.SubprocessError):
                    result["ipv6_error"] = True
            # Replace the pending job atomically, dropping the session and all evidence.
            # A receipt never blocks the next switch or extends the rollback timer.
            try:
                publish(PENDING, dict(token=revision, expires=time.monotonic() + TIMEOUT, result=result))
            except OSError:
                with contextlib.suppress(OSError):
                    PENDING.unlink(missing_ok=True)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                wifi.ubus("session", "destroy", session)
            return result
        if job or wifi.progress(None).get("state") == "working":
            return {"error": "busy"}
        if (
            action not in ("on", "on-protected", "off", "prepare")
            or run(["/sbin/uci", "-q", "changes", "wireless"]).strip()
        ):
            return {"error": "conflict"}
        enabled, sections, current = snapshot()
        target = action != "off"
        check = PENDING.with_suffix(".check")
        if action == "on-protected":
            if not check.is_file():
                return {"error": "return_reset"}
            trial = json.loads(check.read_text())
            if not secrets.compare_digest(trial["token"], revision) or time.monotonic() >= trial["expires"]:
                return {"error": "return_reset"}
            revision = trial["revision"]
        if target == enabled or current != revision or any(
            TRIAL in row for row in wifi.config_rows().values()
        ):
            return {"error": "conflict"}
        if action == "on" and return_configured():
            return {"error": "protected_required"}
        if action == "prepare":
            # Keep all three radios on LAN while testing a separate UCG client.
            check.unlink(missing_ok=True)
            state = probe()
            start = state.get("sample", {})
            if error := return_error(start, state):
                return {"error": error}
            token = secrets.token_hex(16)
            publish(check, dict(token=token, revision=current, baseline=start,
                                expires=time.monotonic() + CHECK_TTL))
            return {"ticket": token}
        if action == "on-protected":
            state = probe()
            if error := check_window(check, trial, state):
                return {"error": error}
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
                if return_error(state["sample"], latest) or time.monotonic() >= trial["expires"]:
                    check.unlink(missing_ok=True)
                    raise ValueError("return tunnel changed")
                job["baseline"] = latest["sample"]
            if (
                snapshot() != (enabled, sections, current)
                or run(["/sbin/uci", "-q", "changes", "wireless"]).strip()
            ):
                raise ValueError("concurrent edit")
            # Publish a complete record immediately before rpcd starts its rollback timer.
            check.unlink(missing_ok=True)
            job["expires"] = time.monotonic() + TIMEOUT
            publish(PENDING, job)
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
            if action != "server":
                if any(row.get(MARKER) == "lan" for row in wifi.config_rows().values()):
                    return {"error": "restore_lan"}
                PENDING.with_suffix(".check").unlink(missing_ok=True)
            return json.loads(run([GATEWAY, action], input=value.encode()))
    try:
        return transaction(action, value)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return {"error": "wait" if action == "confirm" else "unavailable"}
