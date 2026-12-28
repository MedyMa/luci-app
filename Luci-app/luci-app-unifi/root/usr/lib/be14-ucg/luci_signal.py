"""LuCI-only receive chain fallback for verified BE14 associations."""
from radio_stats import missing_signals


def radio_signals(aps, before):
    requests = []
    for ap in aps:
        missing = {s["mac"] for s in ap.get("sta_table") or () if s.get("signal") is None}
        if not missing:
            continue
        port = (ap["name"], ap.get("bssid"), ap.get("essid"), ap.get("radio"))
        if port not in before:
            continue
        records = before[port][1][3]
        if missing.issubset(records):
            requests.append((port[0], records, missing))
    return missing_signals(requests)
