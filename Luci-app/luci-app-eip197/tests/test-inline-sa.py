#!/usr/bin/env python3
"""Exercise the packaged RPC with simulated Inline and Lookaside files."""
from io import BytesIO
from pathlib import Path
from runpy import run_path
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
        if name.endswith('/parameters/gcm_stats') and gcm:
            return BytesIO(b'ready 91 92 1024 0 0 0 0\n')
        return BytesIO(b'')

    with patch('os.path.isdir', lambda name: loaded), patch('builtins.open', read):
        result = status()
    assert result['loaded'] == loaded
    assert ('enc' in result) == (loaded and gcm)
    assert result['sa_valid'] == (counts is not None)
    if counts is not None:
        assert (result['sa'], result['stale']) == counts
    else:
        assert not {'sa', 'stale'} & result.keys()


check(b'', (0, 0))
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
