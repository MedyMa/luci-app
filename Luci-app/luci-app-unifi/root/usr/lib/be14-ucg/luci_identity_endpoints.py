"""Tmpfs hints for bracketing one-shot rpcd polls. No station identities are stored."""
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


def load_ports():
    try:
        fd = os.open(CACHE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                    or st.st_mode & 0o077 or st.st_size > _LIMIT):
                return {}
            raw = stream.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            return {}
        then, rows = json.loads(raw)
        if (type(then) not in (int, float) or not 0 <= time.monotonic() - then <= 120
                or not isinstance(rows, list) or len(rows) > _COUNT or not all(_valid(x) for x in rows)):
            return {}
        return {tuple(row[:4]): row[4] for row in rows}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return {}


def save_ports(ports):
    rows = [[*p, network] for p, network in ports.items()]
    if len(rows) > _COUNT or not all(_valid(row) for row in rows):
        rows = []
    raw = json.dumps([time.monotonic(), rows], ensure_ascii=True).encode()
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(CACHE), mode="wb", delete=False) as tmp:
            name = tmp.name
            tmp.write(raw if len(raw) <= _LIMIT else b"[0,[]]")
        os.replace(name, CACHE)
        name = None
    except OSError:
        pass
    finally:
        if name is not None:
            try:
                os.unlink(name)
            except OSError:
                pass
