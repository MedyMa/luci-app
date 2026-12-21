#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Synthetic S07 receipts only. No network, /proc access or device writes."""
from copy import deepcopy
import errno
import json
from pathlib import Path
import runpy
import struct
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools/s07'))
import sequence as seq
import multicast as asm

token = 0x12345678
ack = dict(state='armed', token=token, request_id='1'*32, arm_id='2'*32)
progress = dict(ack, state='rx-progress', generation=7)
tx, rx = ([seq.receipt(token, i, seq.packet(token, i), side) for i in range(32)]
          for side in ('tx','rx'))
masks = dict(crx=15, drx=15, frames=15, wdma=15, marked=15, copies=15)
window = dict(attempts=32, rings=masks, cx0_batches=2, moved_rings=4, partial=0,
              limit_rings=0, rejected=0, unchecked_moved=0,
              unicast_copy=dict(frames=32, bytes=18048))
row = dict(progress, state='seen', up=0xffffffff, down=0, peer=0, marked=32,
           tdma=32, wdma=32, attempts=32, unique=32, duplicates=0, corrupt=0, window=window)
data = [1, 7, token, 0, 0, 2, 15, 15]
for i in range(4):
    data.extend([8, 8, 8, 8, 4512, 8, 0, 255 << (i*8), 0, 0, 0, 0])


def compare(r, received=rx, witness=progress):
    return seq.compare(tx, received, [ack, r], 'up', request=ack['request_id'], progress=witness)


def ioctl(fd, cmd, buf):
    assert fd == 17 and cmd == 0x80e0527b and len(buf) == 224
    return struct.pack('=56I', *data)


def legacy(*args):
    raise OSError(errno.ENOTTY, 'old RX driver')


rpc = runpy.run_path(str(ROOT/'root/usr/libexec/rpcd/luci.dpdk'))['read_train_rings'].__globals__
rpc.update(time=SimpleNamespace(monotonic=lambda: 100.0), fcntl=SimpleNamespace(ioctl=ioctl))
fd = SimpleNamespace(fileno=lambda: 17)
assert compare(row)['sequence_matches'] and not compare(row)['train_matches']
rpc['read_train_rings'](row, fd)
assert 'train_rings' not in row['window']
assert len(json.dumps(row)) < 4096
rpc.update(probe_gate=lambda *_: 'ready', probe_read=lambda _: deepcopy(row))
public = rpc['probe_status'](None, None)['last']
assert public['train'] and not set(public).intersection(
    ('request_id', 'arm_id', 'token', 'rx_train', 'ring_read_ms', 'rx_witness', 'window'))

for delay in (0, 4999, 5000):
    t = deepcopy(row)
    t['ring_read_ms'] -= delay
    rpc['export_train_rings'](t)
    result = compare(t)
    assert 'rx_train' not in t and 'ring_read_ms' not in t
    assert result['train_matches'] == (delay < 5000)
    assert result['ring_status'] == ('expired' if delay >= 5000 else 'correlated')
    assert not result['hardware_fork_verified']
rpc['export_train_rings'](row)
assert compare(row)['train_matches'] and not compare(row, rx[:-1])['train_matches']
assert not compare(row, witness=dict(progress, generation=8))['train_matches']
for i in range(56):
    if i == 4:
        continue
    t = deepcopy(row)
    t['window']['train_rings'][i] ^= 1
    assert not compare(t)['train_matches'], i
for bad in (None, [], data[:-1], data+[0], [True]+data[1:], data[:-1]+[-1]):
    t = deepcopy(row)
    t['window']['train_rings'] = bad
    assert not compare(t)['train_matches']
# Keep identical aggregate counts and the direction mask. A fourth ring
# that never ran must not be counted as an observed, idle ring.
t = deepcopy(row)
v = t['window']['train_rings']
v[8:20] = [16,16,16,16,9024,16,0,0xff0000ff,0,0,0,0]
v[-12:] = [0]*12
t['window']['rings'] = {k:7 for k in masks}
v[6:8] = [7,7]
t['window']['moved_rings'] = 3
assert compare(t)['ring_status'] == 'incomplete'
v[-12] = 1
t['attempts'] = t['window']['attempts'] = 33
assert compare(t)['train_matches'] and compare(t)['rings']['marked'] == 7
# Exchange a large and a small packet's worth of bytes, preserving the total.
t = deepcopy(row)
t['window']['train_rings'][12] -= 1
t['window']['train_rings'][24] += 1
assert not compare(t)['train_matches']
# Existing train, progress and masks remain usable on older kernels.
def old_ioctl(fd, cmd, buf):
    if cmd == 0x8024527b:
        return struct.pack('=9I',7,token,32,0,0xffffffff,0,0,32,18048)
    if cmd == 0x80205276:
        return struct.pack('=8I',7,15,15,2,15,15,15,15)
    return legacy()
def offline(*args):
    raise OSError('offline')
rpc.update(open=offline, fcntl=SimpleNamespace(ioctl=old_ioctl))
job = dict(ack)
stats = dict(row, frames=32, from_wdma=32, to_wdma=0, both=0, wifi_bytes=18048,
             partial=0, rejected=0, unchecked_moved=0, limit_rings=0, moved_rings=4)
rpc['finish_probe'](job, None, dict(tdma_rx=stats), fd)
assert compare(job)['sequence_matches'] and not compare(job)['train_matches']
# A multicast selector must match the train and the independent binding.
src = '192.168.20.8'
t = deepcopy(row)
t.update(asm_source=asm.selector(src), mode='stock')
t['window']['asm_copy'] = t['window'].pop('unicast_copy')
assert seq.ring_status(t) == 'mismatch'
t['window']['train_rings'][3] = t['asm_source']
binding = dict(error=0, backend=1, armed=0, owned=0, fault=0, split=0, restore=0, bound=0,
               stock=1, members=1, ingress=8, target=10, sender=0xc0a81408, engine=0,
               index=1, binding=1, mdb=1, epoch=1)
t.update(before=binding, after=binding)
sent = [dict(x, source=src) for x in tx]
seen = [dict(x, source=src, local='192.168.20.9', role='wired') for x in rx]
seen.append(dict(state='closed',source=src,local='192.168.20.9',role='wired',count=32,elapsed_ms=50000,quiet_ms=500))
result = asm.compare(sent, None, seen, [ack, progress, t])
assert not result['unicast_verified'] and not result['split_verified']
assert result['ordered'] and not result['hardware_fork_verified']
for bad in (seen[:-1], seen[:-1]+[seen[0],seen[-1]], seen[1:], seen[::-1],
            seen[:-1]+[dict(seen[-1],elapsed_ms=49999)],
            seen[:-1]+[dict(seen[-1],quiet_ms=499)],
            [dict(seen[0],seq=False)]+seen[1:],
            [dict(seen[0],sha256='0'*64)]+seen[1:]):
    try:
        asm.compare(sent,None,bad,[ack,progress,t])
    except ValueError:
        continue
    raise AssertionError('invalid receiver passed')
for change in (dict(binding=2),dict(error=1),dict(backend=True),dict(armed=False),
               dict(target=11),dict(members=2),dict(mdb=2)):
    try:
        asm.compare(sent,None,seen,[ack,progress,dict(t,after=dict(binding,**change))])
    except ValueError:
        continue
    raise AssertionError(change)
print('PASS stock listener completion, duplicate, order, payload, ownership and binding changes')
t['window']['train_rings'][3] ^= 1
try:
    asm.compare(sent, None, seen, [ack, progress, t])
except ValueError:
    pass
else:
    raise AssertionError('wrong multicast source accepted')
print('PASS S07 ring correlation, age, legacy, endpoints and independent ASM source')

# Replay the actual CLI with no network or device dependency.
import subprocess
import tempfile
with tempfile.TemporaryDirectory() as work:
    path=Path(work)/'upload.json'
    evidence=dict(sender=tx,receiver=rx,ack=ack,progress=progress,
                  request=ack['request_id'],seal=row)
    for code,change in [(0,{}),(2,dict(receiver=[])),(2,dict(receiver=rx[::-1])),
                        (2,dict(receiver=rx+[rx[-1]])),(2,dict(request='3'*32)),
                        (2,dict(progress=None)),(2,dict(seal=dict(row,window={}))),
                        (1,dict(sender=tx[:-1]))]:
        path.write_text(json.dumps(dict(evidence,**change)))
        proc=subprocess.run([sys.executable,'-B',ROOT/'tools/s07/mac-tdma.py','--replay',path],
                            text=True,capture_output=True)
        assert proc.returncode==code,(proc.returncode,proc.stderr)
        if code!=1:
            result=json.loads(proc.stdout)
            assert result['train_matches']==(code==0) and not result['hardware_fork_verified']
print('PASS offline unicast CLI replay including loss, duplicate, order, mixed window and missing ring receipt')

# Exercise receive() through the timeout, without binding a real socket.
from unittest.mock import patch
import socket
clock=[0]
packets=[(seq.packet(token,i),(src,asm.SPORT)) for i in range(32)]
def read_datagram(size):
    if packets:
        clock[0]+=0.005
        return packets.pop(0)
    clock[0]=50
    raise socket.timeout
records=[]
with patch('socket.socket') as make, patch.object(asm,'emit',records.append), \
     patch.object(asm.time,'monotonic',lambda:clock[0]), \
     patch.object(asm.time,'monotonic_ns',lambda:int(clock[0]*10**9)):
    make.return_value.__enter__.return_value.recvfrom.side_effect=read_datagram
    asm.receive('192.168.20.9',src,'wired')
assert records[:-1]==seen[:-1] and records[-1]['count']==32
assert records[-1]['elapsed_ms']==50000 and records[-1]['quiet_ms']>=49839
print('PASS actual multicast listener with synthetic socket and monotonic clock')

stats=dict(ps_session='test',npu_milli=19000,rx_observer='sampled',
           tdma_rx=dict(generation=1,stride=1),reduced=False,limited=False)
peak=94999
def reading(*,all_cores):
    assert all_cores is True
    return 19000,peak
service=dict(load_sample=reading,service=lambda:('monitor',1),pair_active=lambda:False,dma_reserved=lambda:False,
             current_sample=lambda pid:dict(source='lan',age_ms=1,stats=stats))
assert asm.healthy(service)=='test'
for flag in (True, None, 0):
    stats['reduced']=flag
    try:
        asm.healthy(service)
    except ValueError:
        continue
    raise AssertionError('unconfirmed load guard accepted')
print('PASS stock ASM rejects throttled and missing load guards')

stats['reduced']=False
for peak in (95000,100000,None,True,-1):
    try:
        asm.healthy(service)
    except ValueError:
        continue
    raise AssertionError('unsafe core peak accepted')
print('PASS stock ASM requests all cores and rejects high or unknown peaks')
