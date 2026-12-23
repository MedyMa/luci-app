#!/usr/bin/env python3
"""Exercise the packaged RPC with simulated Inline and Lookaside files."""
from io import BytesIO
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import patch

status = run_path(str(Path(__file__).resolve().parents[1] / 'root/usr/libexec/rpcd/luci.eip197'))['status']
record = (b'XFRM STATE: spi 0x1f, cdrt_idx   2: INBOUND\n\tState: configured\n'
          b'\tHost bytes: 0\n\tHost packets (TX submitted / RX delivered): 0\n')
rekey = record.replace(b'INBOUND', b'OUTBOUND').replace(b'configured', b'rekey-required')


def check(data, counts=None, loaded=True, gcm=True):
    def read(name, mode='r'):
        if name == '/sys/kernel/debug/mtk_crypto/xfrm_params':
            assert mode == 'rb'
            if data is None:
                raise PermissionError()
            return BytesIO(data)
        if name == '/proc/sys/kernel/random/boot_id':
            return BytesIO(b'11111111-2222-3333-4444-555555555555\n')
        if name.endswith('/parameters/gcm_stats') and gcm:
            return BytesIO(b'ready 91 92 1024 0 0 0 0\n')
        return BytesIO(b'')

    with patch('os.path.isdir', lambda name: loaded), patch('builtins.open', read), \
            patch('os.stat', return_value=SimpleNamespace(st_ino=123)):
        result = status()
        control = status(diagnostics=False)
    assert 'ipsec' not in control and control['sa_valid'] == result['sa_valid']
    assert result['loaded'] == loaded
    assert ('enc' in result) == (loaded and gcm)
    assert result['sa_valid'] == (counts is not None)
    if counts is not None:
        assert (result['sa'], result['stale']) == counts
    else:
        assert not {'sa', 'stale', 'ipsec'} & result.keys()
    return result.get('ipsec')


zero = dict(sa=0, stale=0, packets='0', bytes='0')
assert check(b'', (0, 0)) == dict(tx=zero, rx=zero)
rx = record.replace(b'bytes: 0', b'bytes: 18446744073709551615').replace(b'delivered): 0', b'delivered): 5')
tx = record.replace(b'INBOUND', b'OUTBOUND').replace(b'bytes: 0', b'bytes: 27')
old = rekey.replace(b'bytes: 0', b'bytes: 72')
assert check(rx + tx + old + rx, (3, 1), gcm=False) == dict(
    tx=dict(sa=1, stale=1, bytes='27', packets='0'),
    rx=dict(sa=2, stale=0, bytes='36893488147419103230', packets='10'))
assert check(old, (0, 1)) == dict(tx=dict(zero, stale=1), rx=zero)
check(record.replace(b'INBOUND', b'UNKNOWN'))
print('PASS exact directional host counters, rekey isolation and control compatibility')
check(record, (1, 0))
check(record + rekey, (1, 1))
check(record + rekey, (1, 1), gcm=False)
check(b'State: configured\nState: rekey-required\n')
check(rekey, (0, 1))
check(record + rekey + record, (2, 1), gcm=False)
check(record, loaded=False)
for bad in (None, b'\n', b'unknown', b'\xff', record[:-1], record + b'partial',
            record.replace(b'configured', b'configuredX'), record * 600,
            rekey.replace(b'bytes: 0', b'bytes: 18446744073709551616')):
    check(bad)
print('PASS Inline SA counts, module, read errors, format, truncation, bounds and GCM independence')


def lifetime(inodes):
    def read(name, mode='rb'):
        assert mode == 'rb'
        return BytesIO({
            '/proc/sys/kernel/random/boot_id': b'11111111-2222-3333-4444-555555555555\n',
            '/proc/net/tls_stat': b'TlsRxSw 0\n',
            '/sys/kernel/debug/mtk_crypto/xfrm_params': record,
            status.__globals__['PARAM'] + 'tls_rx_stats': b'1 0 0 0 0 0 0\n',
            status.__globals__['PARAM'] + 'gcm_queue_stats': b'1 2 3\n',
        }.get(name, b''))

    with patch('os.path.isdir', return_value=True), patch('builtins.open', read), \
            patch('os.stat', side_effect=[SimpleNamespace(st_ino=n) if n else FileNotFoundError()
                                          for n in inodes]):
        return status()


s = lifetime([22, 22])
assert (s['sa'], s['tls_rx_hw'], s['rx_queue_full']) == (1, '0', '3')
for pair in ([22, 23], [22, None], [None]):
    s = lifetime(pair)
    assert s['rx_sw'] == '0' and not s['sa_valid']
    assert not {'sa', 'ipsec', 'tls_rx_hw', 'epoch', 'rx_queue_full'} & s.keys()
print('PASS stable, replaced, removed and unavailable sysfs inode')
