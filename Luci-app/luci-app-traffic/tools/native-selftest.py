#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Cloud-only native/reference differential tests. No router or privileges required."""
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import random
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOKEN = '0123456789abcdef0123456789abcdef'
pack = struct.pack


def build(tmp):
    src = tmp / 'src'
    src.mkdir()
    for name in ('Makefile', 'observe.h', 'dns.h', 'packets.h', 'packets.c', 'observer.c', 'window.c', 'identity.c'):
        shutil.copyfile(ROOT / 'src' / name, src / name)
    subprocess.run(['make', '-C', src, 'observer', 'libtraffic.so'], check=True)
    subprocess.run([os.getenv('CC', 'cc'), '-std=c11', '-Wall', '-Wextra', '-O2',
                    ROOT / 'tools/observer-replay.c', src / 'packets.c', '-ljson-c',
                    '-o', tmp / 'replay'], check=True)
    for name in ('worker.py', 'window.py', 'unifi.py', 'identity.py', 'observations.py', 'traffic_native.py'):
        shutil.copyfile(ROOT / 'root/usr/share/traffic' / name, tmp / name)
    shutil.copyfile(src / 'libtraffic.so', tmp / 'libtraffic.so')
    sys.path.insert(0, str(tmp))
    os.environ.pop('TRAFFIC_NATIVE', None)


def packet(body, dp=80, sp=1234, seq=1, flags=24, udp=False, reply=False, v6=False):
    src, dst = ('2001:db8::1', '2001:db8::2') if v6 else ('192.0.2.1', '198.51.100.2')
    if reply:
        src, dst = dst, src
        sp, dp = dp, sp
    addrs = ipaddress.ip_address(src).packed + ipaddress.ip_address(dst).packed
    if udp:
        frame = pack('!4H', sp, dp, len(body) + 8, 0) + body
    else:
        frame = pack('!HHIIBB6x', sp, dp, seq, 0, 80, flags) + body
    proto = 17 if udp else 6
    if v6:
        return pack('!IHBB', 6 << 28, len(frame), proto, 64) + addrs + frame
    return pack('!BBH4xBB2x', 0x45, 0, len(frame) + 20, 64, proto) + addrs + frame


def hello(name, ech=False):
    sni = pack('!HBH', len(name) + 3, 0, len(name)) + name
    extensions = pack('!HH', 0, len(sni)) + sni
    if ech:
        extensions += pack('!HH', 0xfe0d, 0)
    body = b'\x03\x03' + bytes(32) + b'\0\0\2\0\x2f\1\0' + pack('!H', len(extensions)) + extensions
    return b'\x16\x03\x01' + pack('!HI', 4 + len(body), (1 << 24) | len(body)) + body


def query(ident, kind, reply=False, bad=False):
    q = b'\x03www\x07example\x03com\0' + pack('!HH', kind, 1)
    header = pack('!6H', ident, 0x8180 if reply else 0x100, 1, 2 if reply else 0, 0, 0)
    if not reply:
        return header + q
    cname = b'\x03cdn\xc0\x10'
    ip = ipaddress.ip_address('1.2.3.4' if kind == 1 else '2001:db8::3').packed
    data = (b'\xc0\x0c' + pack('!HHIH', 5, 1, 30, len(cname)) + cname +
            cname + pack('!HHIH', kind, 1, 999, len(ip)) + ip)
    return header + q + (data[:-1] if bad else data)


def observations_test():
    import observations

    class Socket:
        def setsockopt(self, _level, _opt, raw):
            count, address = struct.unpack('@HP', raw)
            self.program = ctypes.string_at(address, count * 8)

    control = Path('observer.json')
    for token in (TOKEN, TOKEN[:-1], '"' * 32, TOKEN + '\0'):
        control.write_text(json.dumps(['br-lan', 'auto', token]))
        rc = subprocess.run(['./replay', 'control', 'auto']).returncode
        assert rc == (0 if token == TOKEN else 2)
    control.write_text(json.dumps(['br-lan', 'auto', TOKEN]) + ' false')
    assert subprocess.run(['./replay', 'control', 'auto']).returncode == 2

    get = b'GET /index HTTP/1.1\r\nHost: Test.Example:8080\r\n\r\n'
    tls = hello(b'Tls.Example')
    frames = [(1, packet(get)), (1, None), (2, packet(get.replace(b'Test', b'Other'))), (2, None),
              (3, packet(b'', flags=2)), (3, packet(get[:-2])), (3, None),
              (4, packet(hello(b'cover.example', True), dp=443)), (4, None),
              (5, packet(tls[:28], dp=443, seq=0xfffffff0, v6=True)),
              (6, packet(tls[28:], dp=443, seq=12, v6=True)), (6, None),
              (7, packet(tls[:27], dp=443)), (8, packet(tls[27:], dp=443, seq=29)), (8, None)]
    for kind in (1, 28):
        v6 = kind == 1
        for tick, ident, reply, bad in [(9, 5, False, False), (10, 6, True, False),
                                        (10, 5, True, True), (11, 5, True, False)]:
            frames.append((tick, packet(query(ident, kind, reply, bad), dp=53, udp=True, reply=reply, v6=v6)))
    frames.extend([(12, None), (41, None), (127, None)])
    # Feed every truncation of a valid frame plus malformed wire lengths.
    for raw in (packet(tls, dp=443), packet(query(10, 1, True), dp=53, udp=True, reply=True)):
        frames.extend((128, raw[:i]) for i in range(1, len(raw)))
    frames.append((129, None))

    for mode in ('auto', 'adguard'):
        sock = Socket()
        observations.attach(sock, mode != 'adguard')
        assert subprocess.check_output(['./replay', 'filter', mode]) == sock.program
        obs = observations.Observer(mode)
        expected, raw = [], bytearray()
        for now, frame in frames:
            raw += pack('=dI', now, len(frame or b'')) + (frame or b'')
            if frame is None:
                expected.append([TOKEN, now, obs.snapshot(now)])
            else:
                try:
                    obs.packet(frame, now)
                except (IndexError, ValueError, struct.error):
                    pass
        actual = subprocess.check_output(['./replay', 'frames', mode], input=raw)
        assert [json.loads(line) for line in actual.splitlines()] == expected
        assert expected[1][2][0][1] == '-' and expected[2][2] == expected[3][2] == []
        assert expected[4][2][0][1] == 'tls.example'
        assert len(expected[6][2]) == (3 if mode == 'auto' else 1)
        assert not expected[8][2]

    raw = bytearray()
    def feed(at, frame=b''):
        raw.extend(pack('=dI', at, len(frame)) + frame)

    # LRU eviction, refresh order and expiry at each hard capacity.
    for i in range(8192):
        feed(1, packet(get, sp=1000 + i))
    feed(2, packet(get, sp=1000))
    feed(2, packet(get, sp=9192))
    feed(3)
    feed(122)
    for i in range(129):
        feed(123, packet(tls[:28], dp=443, sp=1000 + i))
    for i in range(129):
        feed(124, packet(tls[28:], dp=443, sp=1000 + i, seq=29))
    feed(124)
    feed(245)
    for i in range(2049):
        feed(246, packet(query(i, 1), dp=53, udp=True))
    feed(247, packet(query(0, 1, True), dp=53, udp=True, reply=True))
    feed(247)
    feed(248, packet(query(1, 1, True), dp=53, udp=True, reply=True))
    feed(248)
    got = subprocess.check_output(['./replay', 'frames', 'auto'], input=raw)
    a, b, c, d, e, f = [json.loads(line)[2] for line in got.splitlines()]
    assert len(a) == 8192 and a[0][4] == 1002 and a[-2][4] == 1000 and a[-1][4] == 9192
    assert not b and len(c) == 128 and c[0][4] == 1001 and not d and not e and len(f) == 1
    print('PASS observer filters, epochs, HTTP conflicts, ECH, split TLS, DNS and truncation')


def window_owners():
    current = {'192.0.2.1': ['02:00:00:00:00:01', '终端 A', True],
               '192.0.2.2': ['02:00:00:00:00:01', '终端 A', True],
               '192.0.2.3': ['02:00:00:00:00:03', 'Ethernet', False]}
    old = dict(current)
    old['192.0.2.3'] = [*current['192.0.2.3'][:2], True]
    return current, old


def profile_window():
    """Compare the same warm workload in separate Linux processes."""
    sys.path.insert(0, os.getcwd())
    import traffic_native
    import window
    native = os.environ['TRAFFIC_NATIVE'] == '1'
    assert (traffic_native.library is not None) == native
    if native:
        def reject_fallback(*args):
            raise AssertionError('native benchmark unexpectedly used the reference reader')
        window.reference_groups = reject_fallback
    current, old = window_owners()
    def once():
        groups, omitted, totals = window.aggregate(current, old, True)
        for _, values in groups[window.LIMIT:]:
            window.combine(omitted, values)
        return groups[:window.LIMIT], omitted, totals
    expected = once()
    start = time.process_time_ns()
    for _ in range(30):
        result = once()
        assert result == expected
    cpu_us = (time.process_time_ns() - start) // 30000
    hwm = next(line for line in Path('/proc/self/status').read_text().splitlines()
               if line.startswith('VmHWM:'))
    print('window 2048 rows', 'native' if native else 'reference',
          'CPU us/scan', cpu_us, 'process peak RSS KiB', int(hwm.split()[1]), flush=True)


def ppe_interval_test():
    import traffic_native
    import window

    def snapshot(tick):
        rows = {key: dict.fromkeys(window.PPE_ORDER, 0) for key in ('2', '0', '1')}
        return dict(boot='boot', start=tick, end=tick + 1, rows=rows)

    old, new = snapshot(100), snapshot(1100)

    def compare(coverage, fast=True):
        with patch.object(traffic_native, 'library', None):
            expected = window.ppe_interval(old, new, 1100, 100)
        assert expected['coverage'] == coverage
        if fast:
            with patch.object(window, 'reference_delta', side_effect=AssertionError('unexpected fallback')):
                assert window.ppe_interval(old, new, 1100, 100) == expected
        else:
            assert window.ppe_interval(old, new, 1100, 100) == expected
        return expected

    for obj in (old, new):
        obj['rows']['0']['mib_read_bytes'] = (1 << 64) - 1
        obj['rows']['0']['ct_written_bytes'] = (1 << 64) - 101
    new['rows']['0']['ct_written_bytes'] += 100
    new['rows']['1']['mib_read_bytes'] = 100
    result = compare('software_epochs')
    assert result['unsettled_change_bytes'] == 0
    assert result['engines']['0']['unsettled_change_bytes'] == -100
    assert result['engines']['1']['unsettled_change_bytes'] == 100
    new['rows']['2']['read_error'] = 1
    compare('limited')
    old['rows']['2']['read_error'] = 2
    compare('reset')
    old['rows']['2']['read_error'] = 1
    new['rows']['2']['mib_read_bytes'] = (1 << 53) - 100
    compare('overflow')
    new['rows']['2']['mib_read_bytes'] -= 1
    compare('software_epochs')
    new['rows']['2']['mib_read_bytes'] = 1 << 53
    compare('overflow', False)
    for invalid in (False, 1 << 64, -1, 0.0):
        new['rows']['2']['mib_read_bytes'] = invalid
        compare('unavailable', False)
    del new['rows']['2']
    compare('unavailable')
    new['end'] = 4101
    compare('unaligned')
    old['boot'] = 'another'
    compare('unavailable')
    print('PASS PPE interval alignment, signed handoffs, totals, resets and overflows')


def catalogue_blocks_test():
    import unifi
    import window

    path = Path('large-catalogue.json')
    data = [dict(id=i, name=f'Application {i:04d}') for i in range(1, 5001)]
    path.write_text(json.dumps(data))
    cache = {}
    assert unifi.load(path, cache)[0] == 'ready'
    previous = cache['raw']
    assert len(previous) > 2 * 65536
    assert unifi.load(path, cache)[0] == 'ready' and cache['raw'] is previous
    path.write_bytes(previous.replace(b'Application 4999', b'Replacement 4999'))
    status, names = unifi.load(path, cache)
    assert status == 'ready' and names['replacement 4999'] == 4999
    assert 'application 4999' not in names
    path.write_bytes(previous[:-1] + b'?')
    assert unifi.load(path, cache) == ('invalid', {}) and cache == {}
    for size in (0, 256, 257):
        owners = {str(i): ['02:00:00:00:00:01', '终端', True] for i in range(size)}
        window.save_snapshot(2, 3, 'test', owners, None)
        assert json.loads(Path('window.state').read_bytes()) == dict(
            end=2, tick=3, epoch='test', owners=owners, paths=1, ppe=None)
    Path('window.state').unlink()
    print('PASS byte-exact catalogue refresh and window state encodings')


def ppe_test():
    import traffic_native
    import window

    header = 'experimental_enabled=1\npoll_active_owned_slots_total=123 poll_enabled=1\n'
    lines = []
    for i in range(3):
        row = {k: j + 1 + i for j, k in enumerate(window.PPE_ORDER)}
        for unit in ('_bytes', '_packets'):
            row['discarded'+unit] = sum(row[k+unit] for k in ('unowned', 'prefill', 'no_ct'))
            row['mib_read'+unit] = (1 << 64) - 1 - i - int(unit == '_packets')
        lines.append(f'ppe={i} other=3 paused=0 quarantine=0 ' +
                     ' '.join(f'{k}={v}' for k, v in reversed(row.items())) + '\n')
    raw = header + ''.join(lines)
    expected = window.reference_ppe(raw)
    assert traffic_native.ppe(raw.encode(), window.PPE_ORDER) == expected
    Path('accounting').write_text(raw)
    with patch.object(window, 'PPE_PATH', 'accounting'):
        with patch.object(window, 'reference_ppe', side_effect=AssertionError('unexpected fallback')):
            assert window.ppe_sample()['rows'] == expected
        with patch.object(traffic_native, 'library', None):
            assert window.ppe_sample()['rows'] == expected
    for bad in (raw[:-1], raw + lines[0], header + ''.join(lines[1:]),
                raw.replace('poll_enabled=1', 'poll_enabled=0'),
                raw.replace('quarantine=0', 'quarantine=1', 1),
                raw.replace('paused=0', 'paused=0 paused=0', 1),
                raw.replace('ppe=1', 'ppe=3'), raw.replace('read_error=', 'unknown='),
                raw.replace('18446744073709551615', '18446744073709551616'),
                raw.replace('18446744073709551615', '1'),
                raw.replace('unowned_bytes=9 ', 'unowned_bytes=18446744073709551615 ', 1),
                raw.replace('ct_written_bytes=3 ', 'ct_written_bytes=18446744073709551615 ', 1)):
        assert traffic_native.ppe(bad.encode(), window.PPE_ORDER) is None
        try:
            window.reference_ppe(bad)
        except (ValueError, KeyError):
            continue
        raise AssertionError('invalid PPE sample accepted')
    print('PASS three PPE engines, u64 limits, incomplete snapshots, vetoes and budget checks')


def windows_test():
    import traffic_native
    import window
    random.seed(123)
    current, old = window_owners()
    rows, up, down = [], 0, 0
    for i in range(2048):
        u, d = random.randint(0, 10), random.randint(0, 10)
        proto = random.choice(['tcp', 'udp', 'icmpv6', 'other'])
        kind = random.choice(['app', 'transport', 'site'])
        name = random.choice(['游戏', 'Media', 'A', 'HTTPS'])
        site = random.choice(['', 'A.example.', 'B.example'])
        ip = random.choice([*current, 'fd00::2'])
        tags = random.choice(['', '\t1\t2\t3\t4', '\t0\t0\t0\t0', '\tbad\t0\t0\t0'])
        rows.append(f'{ip}\t{proto}\t{kind}\t{name}\t{site}\tlocal\t{u}\t{d}{tags}\n')
        up, down = up + u, down + d
    data = ''.join(rows) + f'-\t-\toverflow\t-\t\toverflow\t7\t9\n#totals\t{up+7}\t{down+9}\n'
    Path('window.tsv').write_text(data)
    for enabled in (True, False):
        with patch.object(traffic_native, 'library', None):
            ref, omitted, expected = window.aggregate(current, old, enabled)
        assert len(ref) > window.LIMIT
        for _, values in ref[window.LIMIT:]:
            window.combine(omitted, values)
        with patch.object(window, 'reference_groups', side_effect=AssertionError('unexpected fallback')):
            got = window.aggregate(current, old, enabled)
        assert got == (ref[:window.LIMIT], omitted, expected)
    for mode in ('0', '1'):
        subprocess.run([sys.executable, '-B', ROOT / 'tools/native-selftest.py', '--profile-window'],
                       env=dict(os.environ, TRAFFIC_NATIVE=mode), check=True, timeout=30)
    # Equal totals must preserve first-seen order across the heap boundary.
    Path('window.tsv').write_text(''.join(
        f'192.0.2.1\ttcp\tapp\tG{i}\t\tlocal\t1\t2\n' for i in range(80)) +
        '#totals\t80\t160\n')
    for limit in (0, 1, 48, 80, 100):
        groups, omitted, totals = traffic_native.aggregate(lambda _: ('client', None, None), True, limit)
        n = min(limit, 80)
        assert [key[3] for key, _ in groups] == [f'G{i}' for i in range(n)]
        assert omitted[:2] == [80 - n, 160 - 2 * n] and totals == dict(up=80, down=160)
    for invalid in (data[:-1], data + data, data.replace('#totals', '#totals\t999'),
                    '#totals\t9007199254740992\t0\n', '#totals\t1\t0\n'):
        Path('window.tsv').write_text(invalid)
        assert traffic_native.aggregate(lambda _: (None, None, None), True, 48) is None
    Path('window.tsv').write_bytes(b'-\t-\toverflow\t\xff\t\toverflow\t1\t2\n#totals\t1\t2\n')
    assert traffic_native.aggregate(lambda _: (None, None, None), True, 48) is None
    long_name = '长' * 100
    Path('window.tsv').write_text(f'192.0.2.1\ttcp\tapp\t{long_name}\t\tlocal\t1\t2\n#totals\t1\t2\n')
    assert window.aggregate(current, old, True)[0][0][0][3] == long_name[:96]
    print('PASS native top-48 stable sort, credits, overflow, unconfirmed owners and totals')
    # Use the just-built module for the existing end-to-end window suite.
    before = os.getcwd()
    try:
        runpy.run_path(str(ROOT / 'tools/window-selftest.py'))
    finally:
        os.chdir(before)


def resolver_test():
    import base64
    import identity
    import traffic_native

    now = 1730000000.25
    raw = (b'query[A] Www.Example. from 192.0.2.1\r\n'
           b'reply WWW.example is <CNAME>\n'
           b'cached www.example is 203.0.113.1\n'
           b'query[A] www.example from 192.0.2.2\n'
           b'query[A] www.example from 192.0.2.1\n'
           b'reply www.example is 203.0.113.2\n'
           b'query[AAAA] www.example from 192.0.2.2\n'
           b'reply www.example is 2001:db8::1\n'
           b'syslog 7 FD00::1/9 query[A]\twww.example from fd00::1\n'
           b'syslog 8 fd00::1/9 reply www.example is 203.0.113.2\n'
           b'syslog 7 fd00::1/9 reply www.example is 203.0.113.3\n'
           b'cached www.example is NODATA\n'
           b'cached www.example is\n')
    def reference(data):
        return list(identity.dnsmasq(data.decode('utf-8', 'replace').splitlines()[-4096:], now))

    assert len(reference(raw)) == 3
    for data in (raw, raw + b'\n' * 4095, b'\n' * 4096 + raw, raw + b'X' * 4097 + b'\n',
                 b''.join(f'query[A] d{i}.example from 192.0.2.1\n'
                          f'reply d{i}.example is 203.0.113.1\n'.encode() for i in range(2048))):
        assert traffic_native.dnsmasq(data) is not None
        assert list(identity.dnsmasq(data, now)) == reference(data)
    for data in (raw + b'\xff\n', raw + b'\0\n', raw + b'x\ry\n', raw[:-1]):
        assert traffic_native.dnsmasq(data) is None
        assert list(identity.dnsmasq(data, now)) == reference(data)
    with patch.object(traffic_native, 'library', None):
        assert list(identity.dnsmasq(raw, now)) == reference(raw)

    log = Path('resolver.log')
    log.write_bytes(raw)
    state = {}
    def poll():
        return identity._resolver_logs(state, 'auto', '', str(log), now, set(), 50000, [])
    assert not poll()  # do not import old dnsmasq records on first sight
    log.write_bytes(raw + raw[:-1])
    assert poll() == reference(raw)
    assert state['dnsmasq']['offset'] == len(raw) * 2 - len(b'cached www.example is\n')

    def record(data, **extra):
        row = dict(IP='fd00::1', QH='WWW.Example.COM.', Answer=base64.b64encode(data).decode())
        return json.dumps(dict(row, **extra))
    wire = query(1, 1, True)
    records = [record(wire), record(query(2, 28, True)), record(wire, QH='other.example'),
               record(wire, T='2000-01-01T00:00:00Z'), record(wire, Answer='*'), '{']
    records += [record(wire[:i]) for i in range(len(wire))]
    with patch.object(traffic_native, 'library', None):
        expected = list(identity.adguard(records, now))
    assert len(expected) == 2 and all(row[3] == now + 30 for row in expected)
    with patch.object(identity, 'dns', side_effect=AssertionError('unexpected wire fallback')):
        assert list(identity.adguard(records, now)) == expected
    with patch.object(traffic_native.ct, 'create_string_buffer', side_effect=MemoryError):
        assert list(identity.adguard(records, now)) == expected
        assert list(identity.dnsmasq(raw, now)) == reference(raw)
    print('PASS raw DNS windows, serial isolation, conflicts, AdGuard wire parity and replay')


def cache_worker_test():
    import identity
    import worker
    import window

    src, dst = '192.0.2.1', '198.51.100.2'
    now = 1730000000
    path = Path('cache.json')
    logs = [[src, f'd{i}.example', dst, now + 1 + i // 4] for i in range(1025)]
    state = dict(scope=['auto', 'br-lan', '', ''], token=TOKEN,
                 logs=logs[::-1] + [logs[0], ['192.0.2.8', 'old.example', dst, now + 300]])
    def poll(t, cap, changed=()):
        return identity._resolver_logs(state, 'adguard', '', '', t, changed, cap, [])
    with patch.object(identity, 'tail', return_value=([], {}, True)):
        poll(now, 50000, {'192.0.2.8'})
        identity._save_identity(str(path), state)
        state = json.loads(path.read_text())
        expected = sorted(logs[::-1], key=lambda row: row[3])
        assert state['logs'] == expected
        # No new records. Expire the first four rows, then enforce a lower cap.
        assert poll(now + 1, 50000) == expected[4:]
        assert poll(now + 1, 900) == expected[-900:]
        with patch.object(identity, 'adguard', return_value=[
                (src, 'd1024.example', dst, now + 300),
                (src, 'd1023.example', dst, now),
                (src, 'new.example', dst, now + 400)]):
            poll(now + 2, 900)
        identity._save_identity(str(path), state)
        state = json.loads(path.read_text())
        assert [row[1] for row in state['logs'][-2:]] == ['d1024.example', 'new.example']
        assert len(state['logs']) == 900 and all(row[1] != 'd1023.example' for row in state['logs'])
        assert poll(now + 3, 900, {src}) == []
        identity._save_identity(str(path), state)
        assert json.loads(path.read_text()) == state

    def request(op, fields):
        path.write_bytes(b'\0'.join(fields) + b'\0')
        return worker.handle_request('.', str(path), op, 1, {}, identity, window)
    with patch.object(identity, 'enrich', return_value='response') as enrich, \
            patch.object(window, 'publish') as publish:
        fields = [b'auto', b'br-lan', b'', b'', b'50000', b'neighbours', b'1', b'100', b'', b'', b'']
        assert request('identity', fields) == 'response'
        assert enrich.call_args.args[6:8] == ('neighbours', 3)
        assert request('window', [b'auto', b'5']) == 'published'
        publish.assert_called_once_with('auto', 5, {})
        for invalid in (fields[:-1], fields + [b''], [b'\0' * 524287], [b'x' * 524288]):
            try:
                request('identity', invalid)
            except ValueError:
                continue
            raise AssertionError('invalid request was accepted')
        enrich.assert_called_once()
    print('PASS cached DNS expiration, renewal, cap, IP reuse and bounded worker requests')


def profile_dnsmap():
    """Measure the snapshot and DNS map writes for the same full cache."""
    sys.path.insert(0, os.getcwd())
    import identity
    import traffic_native

    native = os.environ['TRAFFIC_NATIVE'] == '1'
    assert (traffic_native.library is not None) == native
    logs = [('192.0.2.1', f'd{i}.example', '198.51.100.2', 1730000030.25) for i in range(50000)]
    state = dict(logs=logs, logs_ordered=True)
    start = time.process_time_ns()
    for _ in range(5):
        offset = identity._save_identity('identity.json', state)
        rows = identity.publish_dnsmap('.', offset, logs, [])
        assert isinstance(rows, identity.PublishedRows) == native and len(rows) == len(logs)
        del rows
    cpu_us = (time.process_time_ns() - start) // 5000
    hwm = next(line for line in Path('/proc/self/status').read_text().splitlines()
               if line.startswith('VmHWM:'))
    print('DNS snapshot + map 50000 rows', 'native' if native else 'reference',
          'CPU us/scan', cpu_us, 'process peak RSS KiB', int(hwm.split()[1]), flush=True)


def dnsmap_test():
    import identity
    import traffic_native

    src, dst = '192.0.2.1', '198.51.100.2'
    v6 = identity.address('2001:db8::1')
    logs = [(src, f'd{i}.example', dst, 1730000030.25) for i in range(1024)]
    logs += [(v6, 'last.example', v6, 1730000040), logs[0]]
    extra = [(src, 'd0.example', dst, 0, 0), (src, 'd0.example', dst, '12', '443', 'id:1'),
             (src, 'd0.example', dst, 0, 0, 'dual'), (src, 'seen.example', dst, 0, 0)]
    offset = identity._save_identity('identity.json', dict(scope=['自动'], logs=logs))
    snapshot = json.loads(Path('identity.json').read_text())
    assert snapshot['logs'] == list(map(list, logs))
    with patch.object(identity, 'read', side_effect=AssertionError):
        assert identity._read_identity('identity.json') == snapshot
    legacy = Path('identity.json').read_bytes().replace(b'"logs":[\n', b'"logs":[', 1)
    Path('legacy.json').write_bytes(legacy)
    assert identity._read_identity('legacy.json') == snapshot
    identity._save_identity('small.json', dict(logs=logs[:1]))
    assert identity._read_identity('small.json') == dict(logs=[list(logs[0])])
    with patch.object(traffic_native, 'library', None):
        ref = identity.publish_dnsmap('.', offset, logs, extra)
    expected = Path('dnsmap.tsv').read_bytes()
    Path('dnsmap.tsv').unlink()
    rows = identity.publish_dnsmap('.', offset, logs, extra)
    assert isinstance(rows, identity.PublishedRows)
    assert len(rows) == len(ref) == 1028 and Path('dnsmap.tsv').read_bytes() == expected
    assert list(rows) == [tuple(map(str, row)) for row in ref]
    Path('namemap.tsv').write_text('')
    with patch.object(traffic_native, 'library', None):
        assert identity.project_names('.', rows, time.monotonic() + 5, {}) == 'names:1028:1026|'
    # Never publish an incomplete snapshot. The same in-memory rows are
    # sufficient to recover without trusting the damaged cache.
    for n in (len(logs)-1, len(logs)+1):
        assert traffic_native.dnsmap('.', offset, n, extra) is None
    Path('identity.json').write_bytes(Path('identity.json').read_bytes()[:-1])
    assert identity._read_identity('identity.json') == {}
    assert traffic_native.dnsmap('.', offset, len(logs), extra) is None
    assert Path('dnsmap.tsv').read_bytes() == expected
    assert identity.publish_dnsmap('.', offset, logs, extra) == ref
    offset = identity._save_identity('identity.json', dict(logs=logs[:512]))
    assert traffic_native.dnsmap('.', offset, 512, []) == 512
    for mode in ('0', '1'):
        subprocess.run([sys.executable, '-B', ROOT / 'tools/native-selftest.py', '--profile-dnsmap'],
                       env=dict(os.environ, TRAFFIC_NATIVE=mode), check=True, timeout=60)
        with open('dnsmap.tsv') as stream:
            for i in range(50000):
                assert stream.readline() == f'192.0.2.1\td{i}.example\t198.51.100.2\t0\t0\n'
            assert not stream.read(1)
    print('PASS native DNS blocks, deduplication, passive/dual order, truncation and replay')


def identity_test():
    import identity
    import traffic_native

    src, dst = '192.0.2.1', '198.51.100.2'
    def flow(sp, ident='', a=src, b=dst):
        family = 'ipv6' if ':' in a else 'ipv4'
        return f'{family}|tcp|{a}|{sp}|{b}|443|z:0{ident}\t1\t2\n'

    v6a, v6b = 'fd00::1', '2001:db8::1'
    flows = (flow(1, '|id:3') + flow(1, '|id:4') + flow(1, '|id:3') + flow(2) +
             flow(3, '|id:5', v6a, v6b))
    Path('flow.delta').write_text(flows)
    pending = [(src, dst, str(i), '443') for i in (1, 2, 4)]
    pending.append((identity.address(v6a), identity.address(v6b), '3', '443'))
    with patch.object(traffic_native, 'library', None):
        expected = identity.flow_ids('.', pending)
    assert expected == {pending[0]: None, pending[1]: 'legacy', pending[3]: 'id:5'}
    assert traffic_native.flow_ids('.', pending) == expected
    for failure in (MemoryError, OSError):
        with patch.object(traffic_native.ct, 'create_string_buffer', side_effect=failure):
            assert identity.flow_ids('.', pending) == expected
            assert traffic_native.project('.', 1, True, 50000, time.monotonic() + 5) is None
            assert traffic_native.aggregate(lambda _: (None, None, None), True, 48) is None
    Path('flow.delta').write_text(flow(1, '|id:3'))
    options = dict(TRAFFIC_ACTIVE_HINTS='1', TRAFFIC_NAME_LIMIT='50000')
    records = [(src, f's{i}.example', dst if i < 10 else '203.0.113.5', 0, 0) for i in range(256)]
    records += [(src, 's1.example', dst, 12, 443, 'id:1'), (src, '-', dst, 13, 443, 'id:2')]
    labels = ''.join(f's{i}.example\tapp\t应用{i}\n' for i in range(256))
    labels += 'pinned.example\tapp\tPinned\n'
    Path('pins.tsv').write_text('epoch\nkey\tpinned.example\t1\n')
    files = ('active-dns.tsv', 'active-names.tsv', 'newhosts.txt')
    def snapshot(scope, names, project=True, limit=50000):
        options['TRAFFIC_NAME_LIMIT'] = str(limit)
        identity.write('dnsmap.tsv', scope)
        Path('namemap.tsv').write_text(names)
        options['TRAFFIC_ACTIVE_HINTS'] = str(int(project))
        for name in files:
            Path(name).unlink(missing_ok=True)
        with patch.object(traffic_native, 'library', None):
            ref = identity.project_names('.', scope, time.monotonic() + 5, options)
        expected = {name: Path(name).read_bytes() for name in files if Path(name).exists()}
        for name in files:
            Path(name).unlink(missing_ok=True)
        result = traffic_native.project('.', len(scope), project, limit, time.monotonic() + 5)
        assert result == ref, (result, ref)
        assert expected == {name: Path(name).read_bytes() for name in files if Path(name).exists()}
        return result

    filler = 'other.example\tapp\tOther\n'
    assert snapshot(records, labels + filler * 1500).startswith('active:labels:')
    assert snapshot(records, labels.split('\n', 1)[1]).endswith(':1|')
    assert snapshot(records[:10], labels + filler * 1500).startswith('labels:')
    assert snapshot(records, filler * 50001, False).endswith('reset:256|')
    assert snapshot(records, labels, False).startswith('names:')
    # Far more long-lived flow pins than new queries. Exercise hash growth
    # and compare the emitted labels and first-seen order against Python.
    pins = [f'p{i}.example' for i in range(2048)]
    Path('pins.tsv').write_text('epoch\n' + ''.join(f'k{i}\t{p}\t1\n' for i, p in enumerate(pins)))
    large = 's0.example\tapp\tFirst\n' + filler * (150000 - len(pins) - 1)
    large += ''.join(f'{p}\tapp\tPinned\n' for p in pins)
    assert snapshot(records[:1], large, limit=150000).startswith('labels:')
    assert len(Path('active-names.tsv').read_text().splitlines()) == 2049
    Path('pins.tsv').write_text('epoch\nkey\tpinned.example\t1\n')
    Path('flow.delta').write_text(flow(3, '|id:5', v6a, v6b))
    assert snapshot(records, labels).startswith('names:')
    assert traffic_native.project('.', len(records), True, 50000, time.monotonic() - 1) is None
    Path('namemap.tsv').write_bytes(b's0.example\tapp\t\xff\n')
    assert traffic_native.project('.', len(records), True, 50000, time.monotonic() + 5) is None
    # Check the production entry point with a fresh observer epoch and no
    # external programs, CX0 access, network interfaces or resolver logs.
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(identity, 'devices', return_value={}), \
            patch.object(identity, 'cx0', return_value=[]):
        root = Path(directory)
        (root / 'namemap.tsv').write_text('')
        def enrich():
            return identity.enrich(directory, 'independent', 'br-lan', '', '', 50000,
                                   scan_until=time.monotonic() + 5, options={})
        assert json.loads(enrich())['sources'] == []
        token = json.loads((root / 'observer.json').read_text())[2]
        now = time.time()
        (root / 'observed.json').write_text(json.dumps(
            [token, now, [[src, 'seen.example', dst, now + 120, 0, 0]]]))
        assert enrich().startswith('names:1:1|')
        assert (root / 'newhosts.txt').read_text() == 'seen.example\n'
    print('PASS TCP lifetime conflicts, compact IPv6, alias projection, pins, cache reset and deadline')


if __name__ == '__main__':
    if sys.argv[1:] == ['--profile-dnsmap']:
        profile_dnsmap()
        sys.exit(0)
    if sys.argv[1:] == ['--profile-window']:
        profile_window()
        sys.exit(0)
    with tempfile.TemporaryDirectory() as directory:
        previous = os.getcwd()
        try:
            tmp = Path(directory)
            os.chdir(tmp)
            build(tmp)
            import traffic_native
            assert traffic_native.library is not None
            observations_test()
            identity_test()
            resolver_test()
            cache_worker_test()
            dnsmap_test()
            ppe_test()
            ppe_interval_test()
            catalogue_blocks_test()
            windows_test()
        finally:
            os.chdir(previous)
