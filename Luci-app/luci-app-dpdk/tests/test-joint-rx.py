#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Linux foreground session and joint ioctl model. No device or network required."""
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import runpy
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

rpc = runpy.run_path(str(Path(__file__).resolve().parents[1]/'root/usr/libexec/rpcd/luci.dpdk'))
env = rpc['cooperate'].__globals__
assert 'cooperate' not in rpc['METHODS']
session = os.urandom(16).hex()
address = rpc['joint_address'](session)
fd = SimpleNamespace(fileno=lambda: 9)
controller = rpc['JointRX']()
calls = []
telemetry = dict(available=True, schema=1, coverage='complete', unit='mean_core_busy_percent',
                 core_count=5, percent_milli=19000,
                 cores=dict(Core0=0, Core1=0, Core2=95000, Core3=0, CoreM=0))
assert rpc['usage'](telemetry) == (19000, 19000)
assert rpc['usage'](telemetry, all_cores=True) == (19000, 95000)

def packed(n):
    return (n << 20) + 64*n

tdma = dict(generation=17, attempts=4, frames=4, wdma=4, from_wdma=2, to_wdma=3, both=1,
            wifi_bytes=256, wifi_ipv4=4, wifi_ipv6=0, rejected=0, partial=0, limit_rings=0)
receipt = ([17, 256, 1, 2, 1, 0, 0, 0, 4] + [0, 4] + [0]*7 + [0, 256] + [0]*7 +
           [2, packed(4), packed(3), packed(2)] + [0]*9 + [128] + [0]*11)
assert len(receipt) == 52

def ioctl(f, cmd, data):
    assert f == 9
    calls.append(cmd)
    if cmd == 0x40c8527e:
        assert len(data) == 200 and struct.unpack('=II', data[:8]) == (1, peak)
        if legacy:
            raise OSError(errno.ENOTTY, 'legacy')
    else:
        assert cmd == 0x80d0527f and len(data) == 208
        return struct.pack('=52I', *receipt)

def request(**kwargs):
    args = dict(session=session, rx=fd, load=1000, load_at=time.monotonic(),
                permitted=True, stopping=lambda:False)
    args.update(kwargs)
    with ExitStack() as stack:
        p = controller.start(stack, **args)
        if p is None:
            return None
        peer = stack.enter_context(listener.accept()[0])
        peer.settimeout(1)
        controller.finish(p, fd, dict(tdma_rx=tdma))
        return json.loads(peer.recv(4096))

def load(all_cores):
    assert all_cores
    return 0, peak

legacy = False
peak = 95000
with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
    listener.settimeout(1)
    rules = Path(tmp)/'rules'
    rules.write_text('0.0.0.0/0 17 443 443\n')
    env.update(PPE_RULES=rules, PROBE=str(Path(tmp)/'probe'), LOCK=str(Path(tmp)/'lock'),
               pair_active=lambda:False, dma_reserved=lambda:False, load_sample=load)
    with patch.object(env['fcntl'], 'ioctl', ioctl):
        assert request() is None and not calls
        listener.bind(address)
        listener.listen(1)
        # Exercise the actual kernel peer identity before modeling a root CLI.
        if os.geteuid() != 0:
            assert request() is None and not calls
            listener.accept()[0].close()
        env['joint_peer'] = lambda s:(os.getpid(), 0)
        assert request(session='f'*32) is None
        assert request()['state'] == 'paused'
        peak = 90000
        assert request()['state'] == 'paused'
        peak = 89999
        assert request(stopping=lambda:True)['state'] == 'paused'
        assert request(load_at=0)['state'] == 'paused'
        assert request(permitted=False)['state'] == 'paused'
        assert request(rx=None)['state'] == 'unavailable'
        assert not calls
        env['probe_write'](dict(stamp=int(time.monotonic()*1000), session=session, state='queued'))
        assert request()['state'] == 'busy' and not calls
        Path(env['PROBE']).unlink()
        env['pair_active'] = lambda:True
        assert request()['state'] == 'paused' and not calls
        env['pair_active'] = lambda:False
        row = request()
        assert row['state'] == 'seen' and row['cx0_batches'] == 2 and row['destinations'] == 1
        assert row['leaders'] == [128] and row['attributed'] == 128 and row['unattributed'] == 64
        assert row['rx_rules'] == dict(frames=[0,4], bytes=[0,256])
        assert calls == [0x40c8527e, 0x80d0527f]
        for i in (0, 1, 4, 7, 10, 18, 28, 29, 30, 40):
            receipt[i] ^= (1 << 20) if 28 <= i <= 30 else 1
            assert request() == {'state':'unknown'}, i
            receipt[i] ^= (1 << 20) if 28 <= i <= 30 else 1
        legacy = True
        assert request()['state'] == 'unsupported' and calls[-1] == 0x40c8527e
        count = len(calls)
        listener.close()
        assert request() is None and len(calls) == count
print('PASS foreground opt-in, generation, owner, priority, hysteresis, anonymous volumes, legacy and disconnect')

# The foreground monitor, stock train and active probes share this guard.
env["load_sample"] = rpc["load_sample"]
for core in telemetry['cores']:
    for busy in (95000, 94999, 100000):
        data=dict(telemetry,percent_milli=busy//5,
                  cores={k:busy if k==core else 0 for k in telemetry['cores']})
        with patch('subprocess.run',return_value=SimpleNamespace(stdout=json.dumps(data))):
            assert rpc['live_load']()==busy, (core,busy)
            assert rpc['load_sample']()==(busy//5,busy)
print('PASS five separate single-core load limits at 94.999, 95 and 100 percent')
