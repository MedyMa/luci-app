# SPDX-License-Identifier: GPL-2.0-only
"""Read only bounded rings for the identities already validated by status."""
import fcntl
import os
import stat
import struct

PATH = '/var/run/mtk-rate-history.v1'
HEADER = struct.Struct('<16sQQII')
POINT = struct.Struct('<QQQ')
PORTS, NET, AES = 64, 62, 22
BASE = (PORTS + 1) * HEADER.size
SIZE = BASE + (AES + PORTS * NET) * POINT.size


def history(status, crypto=False):
    now = status.get('sampled')
    if type(now) is not int:
        return {}
    try:
        wanted = {}
        if crypto:
            if status.get('state') != 'ready' or status.get('mode') not in ('cpu', 'auto'):
                return {}
            inode = os.stat('/sys/module/crypto_eip_inline').st_ino
            wanted[status['mode'].encode(), inode, 0] = ['eip']
        else:
            for key, p in (status.get('ports') or {}).items():
                if not p.get('up') or type(p.get('index')) is not int:
                    continue
                lab = key in ('dpdklab0', 'dpdklab1', 'dpdkmirror0')
                try:
                    ns = os.stat('/var/run/netns/dpdklab' if lab else '/proc/self/ns/net').st_ino
                except OSError:
                    continue
                wanted.setdefault((p['name'].encode(), p['index'], ns), []).append(key)
        if not wanted:
            return {}
        fd = os.open(PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size != SIZE:
                return {}
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            raw = os.pread(fd, HEADER.size if crypto else BASE, 0)
            rings = []
            for slot, (name, index, ns, head, n) in enumerate(HEADER.iter_unpack(raw)):
                cap = AES if not slot else NET
                keys = wanted.get((name.rstrip(b'\0'), index, ns))
                if not keys or not 0 < n <= cap or head >= cap or (n < cap and head != n):
                    continue
                start = BASE + (0 if not slot else AES + NET * (slot - 1)) * POINT.size
                rings.append((keys, head if n == cap else 0, os.pread(fd, n * POINT.size, start)))
        finally:
            os.close(fd)
        out = {}
        for keys, head, raw in rings:
            split = head * POINT.size
            points = []
            for t, a, b in POINT.iter_unpack(raw[split:] + raw[:split]):
                if not 0 <= now - t <= (63000 if crypto else 305000):
                    continue
                if points and (t <= points[-1][0] or a < points[-1][1] or b < points[-1][2]):
                    points.clear()
                points.append((t, a, b))
            if not points or now - points[-1][0] > (10000 if crypto else 15000):
                continue
            if crypto:
                points = [(t, str(a), str(b)) for t, a, b in points]
            for key in keys:
                out[key] = points
        return out
    except (OSError, struct.error, KeyError, ValueError, TypeError):
        # An upgrade or a concurrent writer must not block live counters.
        return {}
