#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline differential tests. No hardware access or actual ioctl calls."""
import ctypes as ct
import ipaddress as ip
from io import StringIO
import json
import struct
from pathlib import Path
import runpy
import subprocess
import tempfile
from unittest.mock import mock_open, patch
from types import SimpleNamespace

root = Path(__file__).resolve().parents[1]
rpc = runpy.run_path(str(root / 'root/usr/libexec/rpcd/luci.dpdk'))
env = rpc['ppe_window'].__globals__
lan = tuple(map(ip.ip_interface, ('192.0.2.1/24', '192.0.2.129/25', '198.18.0.0/31',
                                 '2001:db8:1::1/65', '169.254.1.1/16', '224.0.0.1/4')))
rules, bank = rpc['ppe_bank']([(ip.ip_network('203.0.113.0/25'), 6, 443, 443),
                               (ip.ip_network('0.0.0.0/0'), 0, 0, 65535),
                               (ip.ip_network('2001:db8:2::/63'), 17, 53, 53)])
flow = dict(enabled=True, rule_bank=bank[:24 * len(rules)].hex())
lines = [
    '192.0.2.2 203.0.113.5 2000 443 6 0 4294967300 1',
    '203.0.113.5 192.0.2.2 443 2000 6 2 66 2',
    '2001:db8:2::a 2001:db8:1::b 53 65535 17 1 67 1',
    '192.0.2.128 203.0.113.5 0 443 6 1 5 1',
    '192.0.2.1 203.0.113.5 0 443 6 0 1 0',
    '192.0.2.3 192.0.2.4 0 53 17 0 23 1',
    '198.18.0.1 203.0.113.7 22 22 6 1 0 0',
    '169.254.1.4 203.0.113.5 0 443 6 1 11 1',
    '224.3.1.4 203.0.113.5 0 443 6 1 12 1',
]


def window(rows, version=2):
    total = 7 + sum(int(row.split()[-2]) for row in rows)
    packets = 3 + sum(int(row.split()[-1]) for row in rows)
    return (f'ppe-delta-v{version} 5000 {total} {packets} 7 1 {len(rows)+1} 3\n' +
            ''.join(row + '\n' for row in rows))


def sample(raw):
    split, review = {}, {}
    report = rpc['ppe_window'](raw, None, lan, flow, split, review,
                               load_at=None, stopping=lambda: False)
    return report, split, review


def capture(buf, expected, device, allowed):
    return bytes(buf), bytes(expected)


def compare(raw):
    rows, reference = rpc['ppe_rows'](raw, lan)
    native, report, summary = rpc['ppe_native'](raw, lan, rules, bank)
    assert reference == report
    with patch.dict(env, ppe_submit=capture):
        for start in range(0, len(rows), 32):
            part = rows[start:start+32]
            old, sums, keys = rpc['ppe_batch'](part, rules, bank, True, None)
            new, expected = rpc['ppe_native_batch'](native, start, len(part), bank, True, None)
            assert old == new and tuple(sums) == struct.unpack_from('<43Q', expected)
            offset = start // 32 * env['_PPE_BATCH_SIZE']
            assert native[offset + 2496] == len(keys)
            for (key, direction), j in keys.items():
                addr = ip.ip_address(key) if key else None
                assert struct.pack('B16sB', addr.version if addr else 0,
                                   addr.packed if addr else b'', direction) == native[
                                       offset+1536+18*j:offset+1554+18*j]
    with patch.dict(env, _ppe_parser=False):
        old = sample(raw)
    with patch.dict(env, ppe_rows=None, ppe_native_batch=None):
        assert old == sample(raw)
        assert old[0]['top'] == rpc['ppe_summary'](summary, None)[3]
        encoded = bytearray()
        report = rpc['ppe_window'](raw, None, lan, flow, encoded, load_at=None,
                                   stopping=lambda: False)
        assert report == old[0] and json.loads(encoded) == old[1]
        record = dict(pid=11, time=1, index=1, name='eth0', source='lan', session='example')
        with patch.dict(env, SAMPLE=str(Path(tmp) / 'sample')):
            rpc['save_clients'](record, encoded, old[2])
            path = Path(tmp) / 'sample.clients'
            assert path.stat().st_mode & 0o777 == 0o600
            assert json.loads(path.read_bytes()) == dict(record, clients=old[1], policy_review=old[2])


def check_reducer(raw):
    batches, report, summary = rpc['ppe_native'](raw, lan, rules, bank)
    parse, reduce, encode = env['_ppe_parser']
    args = [ct.byref(ct.c_char.from_buffer(batches)), len(batches), report['records'],
            report['total'] - report['skipped'], ct.byref(ct.c_char.from_buffer(summary)), len(summary)]
    assert reduce(*args) == 1
    for index, value in ((1, len(batches)-1), (2, 1025), (3, args[3]+1), (5, len(summary)-1)):
        bad = args.copy()
        bad[index] = value
        assert reduce(*bad) == 0
    for offset in (2496, 1536, 1553, 2112, 2112+32*8, 2112+34*8):
        saved = batches[offset]
        batches[offset] = 255
        assert reduce(*args) == 0
        batches[offset] = saved
    with patch.dict(env, _ppe_parser=(parse, lambda *args: 0, encode)):
        assert rpc['ppe_native'](raw, lan, rules, bank) is None
        assert sample(raw)[0]['records'] == report['records']
    with patch.dict(env, _ppe_parser=None), \
         patch.object(ct, 'CDLL', return_value=SimpleNamespace(dpdk_ppe_v1=parse)):
        assert sample(raw)[0]['records'] == report['records'] and env['_ppe_parser'] is False
    encoded = bytearray()
    with patch.dict(env, _ppe_parser=(parse, reduce, lambda *args: 0)):
        rpc['ppe_window'](raw, None, lan, flow, encoded, load_at=None, stopping=lambda: False)
        assert json.loads(encoded) == sample(raw)[1]
    out = ct.create_string_buffer(1024)
    assert reduce(*args) == 1  # failed reductions may leave partial output
    assert encode(args[4], len(summary), out, len(out)) > 2
    assert not encode(args[4], len(summary), out, 3)
    summary[144] = ord('"')
    assert not encode(args[4], len(summary), out, len(out))


def check_mailbox(states):
    raw = window([lines[2]] * 65)
    batches, _, _ = rpc['ppe_native'](raw, lan, rules, bank)

    def run(parser):
        calls, clients, review = [], {}, {}

        def reply(device, opcode, buf, mutate):
            assert opcode == env['PPE_IOCTL'] and mutate
            offset = len(calls) * env['_PPE_BATCH_SIZE']
            state = states[len(calls)]
            calls.append(state)
            if state == 'busy':
                raise BlockingIOError
            if state == 'cx0':
                buf[1732:] = batches[offset+2112:offset+2496]
            return 0

        with patch.dict(env, _ppe_parser=parser, ppe_health='verified', open=mock_open()), \
             patch.object(env['time'], 'monotonic', return_value=1), \
             patch.object(env['time'], 'sleep'), patch.object(env['fcntl'], 'ioctl', reply):
            report = rpc['ppe_window'](raw, 1, lan, flow, clients, review,
                                       load_at=1, stopping=lambda: False)
        assert calls == states
        return report, clients, review

    result = run(env['_ppe_parser'])
    assert result == run(False)
    report, clients, review = result
    assert clients == {'2001:db8:1::b': [65*67, 0]}
    if 'mismatch' in states:
        assert report['cx0_disabled'] and report['errors'] == 1 and not review
    else:
        assert (report['npu'], report['cpu'], report['busy']) == (33, 32, 32)
        assert review == dict(cx0_rows=33, dns_rule_bytes=33*67)


def check_counters():
    def read(value):
        source = StringIO(f'# test-v1 rx tx\n0 {value}\n')
        return list(rpc['observer_rows'](source, 'test', 'rx tx', 1))

    assert read('0000000001') == [dict(rx=0, tx=1)]
    for value in ('1.0', '-1', '+1', '９', '12345678901', '1 2', ''):
        try:
            read(value)
        except ValueError:
            continue
        raise AssertionError('invalid counter accepted')


with tempfile.TemporaryDirectory() as tmp:
    library = Path(tmp) / 'ppe.so'
    env['PPE_LIBRARY'] = str(library)
    raw = window(lines)
    assert sample(raw)[0]['records'] == len(lines) and env['_ppe_parser'] is False
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-O2', '-shared',
                    '-fPIC', '-o', library, root / 'src/ppe.c'], check=True)
    env['_ppe_parser'] = None
    compare(window(lines[:1], 1))
    compare(raw)
    compare(window(lines * 4))
    compare(window(lines[3:6]))
    compare(window([f'2001:db8:1::{i:x} 2001:db8:2::2 0 53 17 0 77 1'
                    for i in range(2, 1026)]))
    compare(window([lines[0]] * 32 + [lines[1]] * 32 + [lines[2]]))
    compare(window([f'192.0.2.{2+i%250} 203.0.113.7 0 443 6 0 0 0' for i in range(1024)]))
    check_reducer(raw)
    check_counters()
    check_mailbox(['cx0', 'busy', 'cx0'])
    check_mailbox(['cx0', 'mismatch'])
    for bad in (raw[:-1], raw.replace('v2', 'v1'), raw.replace('5000', '5001'),
                raw.replace(' 7 1 ', ' 6 1 ', 1), raw.replace(' 65535 ', ' 65536 '),
                raw.replace(' 1 10 3\n', ' 1 9 3\n'), raw.replace(' 10 3\n', ' 10 2\n'),
                raw.replace('4294967300', '18446744073709551616'), raw + '\0\n',
                window([lines[0]] * 1025)):
        assert rpc['ppe_native'](bad, lan, rules, bank) is None
        try:
            sample(bad)
        except ValueError:
            continue
        raise AssertionError('bad PPE window accepted')
    native, _, _ = rpc['ppe_native'](raw, lan, rules, bank)
    with patch.object(env['fcntl'], 'ioctl', side_effect=AssertionError('cancelled')):
        assert rpc['ppe_native_batch'](native, 0, len(lines), bank, True, lambda: False)[0] == 'cpu'
    with patch.object(env['fcntl'], 'ioctl', return_value=0):
        assert rpc['ppe_native_batch'](native, 0, len(lines), bank, True, lambda: True)[0] == 'mismatch'
    print('PASS PPE v1/v2, ABI, cross-batch totals, Top 5, split, fallback, bounds, CX0 and DNS')
