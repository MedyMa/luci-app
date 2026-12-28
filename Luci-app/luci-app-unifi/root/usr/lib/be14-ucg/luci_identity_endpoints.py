"""Private tmpfs records for LuCI polls. Never used for UCG informs."""
import ipaddress
import json
import os
import re
import stat
import tempfile
import time

CACHE = "/tmp/be14-luci-identity-ports-v2"
_LIMIT = 16384
_COUNT = 64


def _valid(row):
    if not isinstance(row, list) or len(row) != 5:
        return False
    n, b, s, r, net = row
    try:
        size = len(s.encode("utf-8")) if isinstance(s, str) else 0
    except UnicodeError:
        return False
    return (isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", n)
            and isinstance(b, str) and re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", b)
            and 0 < size <= 32
            and r in ("ng", "na", "6e") and (net is None or isinstance(net, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", net)))


def _load(path, valid, ttl):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_mode & 0o077 or st.st_size > _LIMIT):
                return []
            raw = stream.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            return []
        then, rows = json.loads(raw)
        if (type(then) not in (int, float) or not 0 <= time.monotonic() - then <= ttl
                or not isinstance(rows, list) or len(rows) > _COUNT or not all(valid(x) for x in rows)):
            return []
        return rows
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return []


def _save(path, rows, valid):
    if len(rows) > _COUNT or not all(valid(row) for row in rows):
        rows = []
    raw = json.dumps([time.monotonic(), rows], ensure_ascii=True).encode()
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), mode="wb", delete=False) as tmp:
            name = tmp.name
            tmp.write(raw if len(raw) <= _LIMIT else b"[0,[]]")
        os.replace(name, path)
        name = None
    except OSError:
        pass
    finally:
        if name is not None:
            try:
                os.unlink(name)
            except OSError:
                pass


def load_ports():
    return {tuple(row[:4]): row[4] for row in _load(CACHE, _valid, 120)}


def save_ports(ports):
    _save(CACHE, [[*p, net] for p, net in ports.items()], _valid)


def _source(row):
    if not isinstance(row, list) or len(row) != 5:
        return False
    session, addr, port, bridge, seen = row
    try:
        return (isinstance(session, str) and re.fullmatch("[a-f0-9]{64}", session)
                and isinstance(addr, str) and str(ipaddress.IPv4Address(addr)) == addr
                and type(port) is int and type(bridge) is int and port != bridge
                and min(port, bridge) > 0 and type(seen) is int and seen >= 0)
    except ValueError:
        return False


def load_sources():
    return {k: values for k, *values in _load(CACHE + "-sources", _source, 300)}


def save_sources(sources):
    _save(CACHE + "-sources", [[k, *values] for k, values in sources.items()], _source)
