# SPDX-License-Identifier: Apache-2.0
"""Bounded in-process fast paths. No native code owns a committed ledger."""
import os

library = None
if os.getenv('TRAFFIC_NATIVE') != '0':
    try:
        import ctypes as ct
        _lib = ct.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'libtraffic.so'))
        _owner = ct.CFUNCTYPE(ct.c_int, ct.c_char_p)
        _lib.traffic_window.argtypes = [_owner, ct.c_int, ct.c_uint, ct.c_char_p, ct.c_size_t]
        _lib.traffic_window.restype = ct.c_int
        _lib.traffic_project.argtypes = [ct.c_char_p, ct.c_uint, ct.c_int, ct.c_uint, ct.c_double,
                                        ct.c_char_p, ct.c_size_t]
        _lib.traffic_project.restype = ct.c_int
        _lib.traffic_bind.argtypes = [ct.c_char_p, ct.c_char_p, ct.c_uint, ct.c_char_p, ct.c_size_t]
        _lib.traffic_bind.restype = ct.c_int
        if hasattr(_lib, 'traffic_hw_ids'):
            _lib.traffic_hw_ids.argtypes = [ct.c_char_p, ct.c_char_p, ct.c_char_p, ct.c_uint,
                                            ct.c_char_p, ct.c_size_t]
            _lib.traffic_hw_ids.restype = ct.c_int
        library = _lib
        if hasattr(_lib, 'traffic_ppe_delta'):
            _lib.traffic_ppe_delta.argtypes = [ct.POINTER(ct.c_uint64), ct.c_size_t,
                                               ct.POINTER(ct.c_int64), ct.c_size_t]
            _lib.traffic_ppe_delta.restype = ct.c_int
        if hasattr(_lib, 'traffic_ppe'):
            _lib.traffic_ppe.argtypes = [ct.c_char_p, ct.c_size_t, ct.POINTER(ct.c_uint64), ct.c_size_t]
            _lib.traffic_ppe.restype = ct.c_int
        if hasattr(_lib, 'traffic_dnsmap'):
            _lib.traffic_dnsmap.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_uint, ct.c_char_p, ct.c_uint]
            _lib.traffic_dnsmap.restype = ct.c_int
        if hasattr(_lib, 'traffic_dnsmasq'):
            _lib.traffic_dnsmasq.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_char_p, ct.c_size_t]
            _lib.traffic_dnsmasq.restype = ct.c_int
        if hasattr(_lib, 'traffic_adguard'):
            _lib.traffic_adguard.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_char_p, ct.c_char_p,
                                            ct.c_char_p, ct.c_size_t]
            _lib.traffic_adguard.restype = ct.c_int
    except (ImportError, AttributeError, OSError):
        pass


def hw_ids(directory, tick, addresses):
    if not hasattr(library, 'traffic_hw_ids') or not 0 < len(addresses) <= 1024:
        return {}
    keys = ct.create_string_buffer('\n'.join(addresses).encode('ascii'))
    result = ct.create_string_buffer(len(addresses) * 24)
    if not library.traffic_hw_ids(os.fsencode(directory), str(tick).encode('ascii'),
                                  keys, len(addresses), result, len(result)):
        return {}
    raw = result.raw
    return {ip: raw[i:i+24].split(b'\0', 1)[0].decode('ascii')
            for i, ip in zip(range(0, len(raw), 24), addresses) if raw[i]}


def ppe_delta(previous, current, fields, delta_fields):
    if not hasattr(library, 'traffic_ppe_delta'):
        return None
    import struct
    try:
        # Use native-endian unsigned packing with range checks. ctypes
        # constructors would silently truncate oversized Python integers.
        size = len(fields)
        snapshots = (ct.c_uint64 * (6 * size))()
        rows = (ct.c_int64 * (4 * len(delta_fields)))()
        offset = 0
        for snapshot in (previous, current):
            for key in current:
                values = tuple(map(snapshot[key].__getitem__, fields))
                if not all(type(value) is int for value in values):
                    return None
                struct.pack_into('=18Q', snapshots, offset, *values)
                offset += size * 8
        code = library.traffic_ppe_delta(snapshots, len(snapshots), rows, len(rows))
        if code == -1:
            return 'reset'
        if code == -2:
            return 'overflow'
        if code == 1:
            output = struct.iter_unpack('=20q', rows)
            engines = {key: dict(zip(delta_fields, next(output))) for key in current}
            return dict(zip(delta_fields, next(output))), engines
    except (MemoryError, OSError, KeyError, TypeError, AttributeError, struct.error, OverflowError):
        pass
    return None


def ppe(raw, fields):
    if not hasattr(library, 'traffic_ppe') or len(raw) > 32768:
        return None
    try:
        width = len(fields)
        values = (ct.c_uint64 * (3 * width))()
        data = ct.create_string_buffer(raw)
        if library.traffic_ppe(data, len(raw), values, len(values)):
            return {str(i): dict(zip(fields, values[i*width:(i+1)*width])) for i in range(3)}
    except (MemoryError, OSError):
        pass
    return None


def aggregate(resolve, enabled, limit):
    if library is None:
        return None
    owners = [(None, None, None)]
    indices = {owners[0]: 0}

    def lookup(raw):
        try:
            owner = resolve(raw.decode('ascii'))
            if owner not in indices:
                indices[owner] = len(owners)
                owners.append(owner)
            return indices[owner]
        except Exception:
            # ctypes cannot propagate exceptions from callbacks.
            return -1

    try:
        callback = _owner(lookup)
        buf = ct.create_string_buffer((limit + 2) * 1280)
    except (MemoryError, OSError):
        return None
    if not library.traffic_window(callback, enabled, limit, buf, len(buf)):
        return None
    result = []
    try:
        *lines, tail, totals = buf.value.decode('utf-8').rstrip('\n').split('\n')
        for line in lines:
            owner, app, site, proto, evidence, transport, *values = line.split('\t')
            key = (*owners[int(owner)], app or None, site or None, proto, evidence, transport or None)
            result.append((key, list(map(int, values))))
        omitted = list(map(int, tail.split('\t')[1:]))
        _, up, down, *_ = totals.split('\t')
        return result, omitted, dict(up=int(up), down=int(down))
    except (UnicodeError, ValueError, IndexError, MemoryError):
        return None


def dnsmasq(raw):
    if not hasattr(library, 'traffic_dnsmasq') or not 0 < len(raw) <= 524288:
        return None
    try:
        # Each output reuses its hostname and adds at most two expanded IPs.
        buf = ct.create_string_buffer(len(raw) + 80 * min(4096, raw.count(b'\n')) + 1)
        size = library.traffic_dnsmasq(raw, len(raw), buf, len(buf))
        if 0 <= size < len(buf):
            return buf[:size].decode('ascii').splitlines()
    except (MemoryError, OSError, UnicodeError):
        pass
    return None


def adguard_reader():
    if not hasattr(library, 'traffic_adguard'):
        return None
    try:
        buf = ct.create_string_buffer(8192)
    except (MemoryError, OSError):
        return None

    def parse(data, ip, qh):
        if '\0' in ip or '\0' in qh:
            return None
        try:
            size = library.traffic_adguard(data, len(data), ip.encode('ascii'), qh.encode('ascii'),
                                           buf, len(buf))
            if 0 <= size < len(buf):
                return buf[:size].decode('ascii').splitlines()
        except (MemoryError, OSError, UnicodeError):
            pass
        return None
    return parse


def dnsmap(directory, offset, logs, extras):
    if (not offset or not hasattr(library, 'traffic_dnsmap') or
            not 0 < logs <= 50000 or len(extras) > 16384):
        return None
    try:
        # The native reader tokenizes in place. Avoid retaining both a
        # Python string list and a second copy of a busy observer burst.
        raw = bytearray()
        for row in extras:
            raw.extend(('\t'.join(map(str, row)) + '\n').encode('ascii'))
        if b'\0' in raw:
            return None
        raw.append(0)
        buf = (ct.c_char * len(raw)).from_buffer(raw)
        return library.traffic_dnsmap(os.fsencode(directory), offset, logs, buf, len(extras)) or None
    except (MemoryError, OSError, UnicodeError):
        return None


def project(directory, rows, active, limit, deadline):
    if library is None:
        return None
    try:
        buf = ct.create_string_buffer(96)
        if library.traffic_project(os.fsencode(directory), rows, active, limit, deadline, buf, len(buf)):
            return buf.value.decode('ascii')
    except (MemoryError, OSError, UnicodeError):
        return None
    return None


def flow_ids(directory, pending):
    if library is None or not 0 < len(pending) <= 8192:
        return None
    try:
        keys = ct.create_string_buffer('\n'.join('|'.join(k) for k in pending).encode('ascii'))
        out = ct.create_string_buffer(len(pending) * 32)
        if not library.traffic_bind(os.fsencode(directory), keys, len(pending), out, len(out)):
            return None
        ids = {}
        for i, key in enumerate(pending):
            value = out[i*32:(i+1)*32].partition(b'\0')[0]
            if value:
                ids[key] = None if value == b'-' else value.decode('ascii')
        return ids
    except (MemoryError, OSError, UnicodeError):
        return None
