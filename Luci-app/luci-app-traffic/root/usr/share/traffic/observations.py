# SPDX-License-Identifier: Apache-2.0
"""Bounded, read-only LAN observations. Keep only address/host hints in RAM."""
import ipaddress
import json
import os
import re
import socket
import select
from contextlib import ExitStack
import struct
import sys
import time


def read(path, default=None):
    try:
        with open(path) as stream:
            return json.load(stream)
    except (OSError, ValueError, RecursionError):
        return default


def mac(value):
    value = value.lower()
    if (re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', value) and
            value != '00:00:00:00:00:00' and not int(value[:2], 16) & 1):
        return value
    raise ValueError('MAC')


def address(value):
    if isinstance(value, str) and '%' in value:
        raise ValueError('scoped address')
    return ipaddress.ip_address(value).exploded


def hostname(value):
    name = value.lower().removesuffix('.')
    labels = name.split('.')
    if (len(name) > 253 or len(labels) < 2 or labels[-1].isdigit() or
            any(not re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in labels)):
        raise ValueError('hostname')
    return name


def word(buf, p):
    return struct.unpack_from('!H', buf, p)[0]


def dns_name(data, p):
    labels, end = [], None
    for _ in range(128):
        n = data[p]
        if not n:
            return hostname('.'.join(labels)), end or p + 1
        if n >= 192:
            offset = word(data, p) & 0x3fff
            if offset >= p:
                break
            end = end or p + 2
            p = offset
            continue
        if n > 63:
            break
        label = data[p+1:p+1+n].decode('ascii')
        if '.' in label:
            break
        labels.append(label)
        p += 1 + n
    raise ValueError('DNS name')


def dns(data, reply):
    ident, flags, questions, answers = struct.unpack_from('!4H', data)
    if (flags & 0xfa0f) != (0x8000 if reply else 0) or questions != 1 or answers > 128:
        raise ValueError('DNS header')
    name, pos = dns_name(data, 12)
    kind, cls = struct.unpack_from('!HH', data, pos)
    if kind not in (1, 28) or cls != 1:
        raise ValueError('DNS question')
    pos += 4
    links, records = {}, []
    for _ in range(answers if reply else 0):
        owner, pos = dns_name(data, pos)
        typ, cls, ttl, size = struct.unpack_from('!HHIH', data, pos)
        pos += 10
        end = pos + size
        if end > len(data) or cls != 1:
            raise ValueError('DNS answer')
        if typ == 5:
            alias, stop = dns_name(data, pos)
            if stop != end or owner in links:
                raise ValueError('CNAME')
            links[owner] = alias, ttl
        elif typ == kind and size == (4 if typ == 1 else 16):
            records.append((owner, address(data[pos:end]), ttl))
        pos = end
    target, lifetime = name, 600
    for _ in range(16):
        if target not in links:
            break
        target, ttl = links[target]
        lifetime = min(lifetime, ttl)
    if target in links:
        raise ValueError('CNAME chain')
    return (ident, name, kind), [(ip, min(lifetime, ttl)) for owner, ip, ttl in records if owner == target]


def tls_host(data):
    # One complete ClientHello. Never treat an ECH cover name as a site.
    if data[:2] != b'\x16\x03' or data[5] != 1:
        return None
    end = 9 + int.from_bytes(data[6:9], 'big')
    if not end <= 5 + word(data, 3) <= len(data):
        return None
    p = 44 + data[43]
    p += 2 + word(data, p)
    p += 1 + data[p]
    if p + 2 + word(data, p) != end:
        return None
    p += 2
    host = None
    while p < end:
        typ, n = struct.unpack_from('!HH', data, p)
        p += 4
        if p + n > end or typ == 0xfe0d:
            return None
        if typ == 0:
            if (host or n < 6 or word(data, p) != n-2 or data[p+2] or
                    word(data, p+3) != n-5):
                return None
            host = hostname(data[p+5:p+n].decode('ascii'))
        p += n
    return host


def http_host(data):
    head, sep, _ = data.partition(b'\r\n\r\n')
    lines = head.split(b'\r\n')
    if not sep or not re.fullmatch(rb'[A-Z]+ /[^\s]* HTTP/1\.[01]', lines[0]):
        return None
    hosts = [line[5:].strip() for line in lines[1:] if line[:5].lower() == b'host:']
    if len(hosts) == 1 and re.fullmatch(rb'[^:]+(:[0-9]{1,5})?', hosts[0]):
        return hostname(hosts[0].split(b':')[0].decode('ascii'))


def attach(sock, allow_dns):
    # Classic BPF on a cooked packet socket, L3 offset zero. Reject fragments,
    # extension chains and TCP bulk data before copying anything to userspace.
    import ctypes as ct
    code, labels = [], {}

    def emit(op, value, yes=0, no=0):
        code.append((op, yes, no, value))

    def label(name):
        labels[name] = len(code)

    emit(0x30, 0)  # load byte
    emit(0x15, 0x45, 'v4')
    emit(0x54, 0xf0)
    emit(0x15, 0x60, 'v6', 'drop')
    label('v4')
    emit(0x28, 6)
    emit(0x45, 0x3fff, 'drop')
    emit(0x01, 20)  # X = L4 offset
    emit(0x30, 9)
    emit(0x15, 6, 'tcp')
    emit(0x15, 17, 'udp', 'drop')
    label('v6')
    emit(0x01, 40)
    emit(0x30, 6)
    emit(0x15, 6, 'tcp')
    emit(0x15, 17, 'udp', 'drop')
    label('udp')
    if allow_dns:
        emit(0x48, 0)  # halfword [X + 0]
        emit(0x15, 53, 'keep')
        emit(0x48, 2)
        emit(0x15, 53, 'keep', 'drop')
    else:
        emit(0x06, 0)
    label('tcp')
    emit(0x48, 2)
    for port in (80, 8080, 8000, 8880, 443, 8443):
        emit(0x15, port, 'header')
    emit(0x15, 9443, 'header', 'drop')
    label('header')
    emit(0x50, 13)
    emit(0x45, 2, 'keep')  # invalidate on SYN
    # The tail of a split ClientHello often starts with opaque key bytes.
    # Accept short PSH tails on TLS ports, keep only exact continuations.
    emit(0x45, 8, 0, 'prefix')
    emit(0x80, 0)
    emit(0x25, 768, 'prefix')
    emit(0x48, 2)
    for port in (443, 8443, 9443):
        emit(0x15, port, 'keep')
    label('prefix')
    emit(0x50, 12)
    emit(0x54, 0xf0)
    emit(0x74, 2)
    emit(0x0c, 0)  # add X
    emit(0x07, 0)  # TAX
    emit(0x48, 0)
    for prefix in (b'\x16\x03', b'GE', b'PO', b'HE', b'PU', b'OP', b'PA', b'DE'):
        emit(0x15, int.from_bytes(prefix, 'big'), 'keep')
    label('drop')
    emit(0x06, 0)
    label('keep')
    emit(0x06, 4096)

    def jump(dst, i):
        return labels[dst] - i - 1 if dst else 0

    raw = b''.join(struct.pack('=HBBI', op, jump(y, i), jump(n, i), k)
                   for i, (op, y, n, k) in enumerate(code))
    instructions = ct.create_string_buffer(raw)
    sock.setsockopt(socket.SOL_SOCKET, 26, struct.pack('@HP', len(code), ct.addressof(instructions)))


def insert(table, key, value, limit):
    table.pop(key, None)
    if len(table) >= limit:
        del table[next(iter(table))]
    table[key] = value


class Observer:
    def __init__(self, mode):
        self.mode = mode
        self.pending = {}
        self.names = {}
        self.partial = {}

    def packet(self, raw, now):
        if raw[0] == 0x45 and not word(raw, 6) & 0x3fff:
            proto, src, dst, p, end = raw[9], raw[12:16], raw[16:20], 20, word(raw, 2)
        elif raw[0] >> 4 == 6:
            proto, src, dst, p, end = raw[6], raw[8:24], raw[24:40], 40, 40 + word(raw, 4)
        else:
            return
        sport, dport = struct.unpack_from('!HH', raw, p)
        src, dst = address(src), address(dst)
        if not sport or not dport:
            return
        if proto == 17 and self.mode != 'adguard' and 53 in (sport, dport):
            if end > len(raw) or p + word(raw, p+4) != end:
                return
            reply = sport == 53
            question, answers = dns(raw[p+8:end], reply)
            if not reply:
                insert(self.pending, (src, dst, sport, question), now + 5, 2048)
            elif self.pending.pop((dst, src, dport, question), 0) >= now:
                for ip, ttl in answers:
                    insert(self.names, (dst, ip, 0, 0, question[1]), now + ttl, 8192)
        elif proto == 6:
            key = src, dst, sport, dport, ''
            if raw[p+13] & 2:
                self.names.pop(key, None)
                self.partial.pop(key, None)
                return
            hlen = (raw[p+12] >> 4) * 4
            if hlen < 20 or p + hlen >= end:
                return
            payload = raw[p+hlen:end]
            if dport in (443, 8443, 9443):
                seq = struct.unpack_from('!I', raw, p+4)[0]
                part = self.partial.pop(key, None)
                if part and now < part[0] and seq == part[1]:
                    payload = part[2] + payload
                if len(payload) < 6 or payload[:2] != b'\x16\x03' or payload[5] != 1:
                    return
                size = word(payload, 3) + 5
                if len(payload) < size <= 4096 and end <= len(raw):
                    seq = (seq + end - p - hlen) & 0xffffffff
                    insert(self.partial, key, (now + 2, seq, payload), 128)
                    return
                host = tls_host(payload)
            else:
                host = http_host(payload)
            if host:
                old = self.names.get(key)
                if old and old[0] > now and old[1] != host:
                    host = '-'  # multiple HTTP authorities on the same tuple
                insert(self.names, key, (now + 120, host), 8192)

    def snapshot(self, now):
        rows = []
        for key, val in list(self.names.items()):
            src, dst, sp, dp, name = key
            until, host = val if sp else (val, name)
            if until <= now:
                del self.names[key]
            else:
                rows.append([src, host, dst, until, sp, dp])
        self.partial = {k: item for k, item in self.partial.items() if item[0] > now}
        self.pending = {k: t for k, t in self.pending.items() if t > now}
        return rows


def save(path, obj):
    with open(path + '.new', 'w') as f:
        json.dump(obj, f, separators=(',', ':'))
    os.replace(path + '.new', path)


def monitor(directory):
    os.umask(0o077)
    control = directory + '/observer.json'
    while True:
        try:
            with open(control) as f:
                request = json.load(f)
            dev, mode, token = request
            obs = Observer(mode)
            with ExitStack() as stack:
                ports = dev.split(',')
                if not 1 <= len(ports) <= 4 or len(set(ports)) != len(ports):
                    raise ValueError('interfaces')
                indices = [socket.if_nametoindex(port) for port in ports]
                sockets = []
                for port in ports:
                    sock = stack.enter_context(socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, 0))
                    attach(sock, mode != 'adguard')
                    sock.bind((port, 3))
                    sock.setblocking(False)
                    sockets.append(sock)
                deadline = 0
                count = 0
                while True:
                    now = time.monotonic()
                    if now >= deadline:
                        with open(control) as f:
                            if json.load(f) != request:
                                break
                        if [socket.if_nametoindex(port) for port in ports] != indices:
                            break
                        save(directory + '/observed.json', [token, time.time(), obs.snapshot(time.time())])
                        deadline = now + 1
                        count = 0
                    if count >= 1024:
                        time.sleep(max(0, deadline - time.monotonic()))
                        continue
                    for sock in select.select(sockets, [], [], max(0, deadline - now))[0]:
                        if count >= 1024:
                            break
                        try:
                            data = sock.recv(4096)
                            count += 1
                            obs.packet(data, time.time())
                        except (BlockingIOError, ValueError, struct.error, IndexError):
                            continue
        except (OSError, ValueError):
            time.sleep(2)


if __name__ == '__main__':
    monitor(sys.argv[1])
