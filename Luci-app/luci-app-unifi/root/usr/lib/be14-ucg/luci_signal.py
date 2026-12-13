"""LuCI-only receive chain fallback for verified BE14 associations."""
from array import array
import fcntl
from pathlib import Path
import socket
import struct

_ABI = Path("/sys/module/mt_wifi/parameters/be14_rate_retry_abi")
_REQ = struct.Struct("@16sPHH")
# MT7990 WEXT RT_802_11_MAC_TABLE_FIX on little-endian AArch64:
# header Num, then Addr, AvgRssi[4], AvgSnr and padding/other fields.
_ROW = struct.Struct("<x6s5x4bB63x")
_CAP = 8 + 544 * _ROW.size


def _chains(ifname, expected):
    # iwinfo "info" on this backend returns TX power as signal. Request
    # per-station ACK RSSI instead, without enabling rate resampling.
    buf = array("B", bytes(65535))
    req = bytearray(_REQ.pack(ifname.encode(), buf.buffer_info()[0], _CAP, 0x4d37).ljust(32, b"\0"))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock, 0x8bff, req)
    _, _, size, flag = _REQ.unpack_from(req)
    count, = struct.unpack_from("<Q", buf)
    if flag != 0x4d37 or size != _CAP or count > 544 or count != len(expected):
        return {}
    seen, signals = set(), {}
    for i in range(count):
        mac, *chains, snr = _ROW.unpack_from(buf, 8 + i * _ROW.size)
        link = mac.hex(":")
        if link not in expected or link in seen:
            return {}
        seen.add(link)
        # Never recover a wrapped noise sample or the invalid RCPI sentinel.
        valid = [v for v in chains if -127 < v < 0 and v - snr >= -128]
        if valid:
            signals[link] = max(valid)
    return signals


def radio_signals(aps, before):
    signals = {}
    for ap in aps:
        missing = {s["mac"] for s in ap.get("sta_table") or () if s.get("signal") is None}
        if not missing:
            continue
        port = (ap["name"], ap.get("bssid"), ap.get("essid"), ap.get("radio"))
        if port not in before:
            continue
        records = before[port][1][3]
        if not missing.issubset(records):
            continue
        try:
            if _REQ.size != 28 or _ABI.read_bytes().strip() != b"1":
                break
            for link, dbm in _chains(port[0], records).items():
                if link in missing:
                    signals[port[0], link] = dbm
        except OSError:
            continue
    return signals
