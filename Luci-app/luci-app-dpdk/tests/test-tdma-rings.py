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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools/s07'))
import sequence as seq
import multicast as asm

def check_group_learning():
    idle = dict(backend=1, armed=0, split=0, restore=0, owned=0, fault=0, bound=0, error=0, epoch=3)
    rpc = dict(service=lambda: ('monitor', 42), current_sample=lambda pid: {},
               probe_gate=lambda r, p: 'ready', ppe_snapshot=lambda: {}, probe_read=lambda s: None)
    src = '192.0.2.1'
    def arm():
        asm.arm_group(rpc, 5, idle, src)
    with patch.object(asm.time, 'sleep'), patch.object(asm, 'healthy') as healthy, \
            patch.object(asm, 'get_state', return_value=idle) as read, patch.object(asm, 'set_state') as write:
        write.side_effect = [OSError(errno.ENOENT, ''), OSError(errno.EBUSY, ''), None]
        arm()
        assert write.call_count == 3 and healthy.call_count == 2
        for changes in (dict(armed=1), dict(epoch=4), dict(fault=1), {}):
            read.return_value = dict(idle, **changes)
            write.reset_mock()
            write.side_effect = OSError(errno.EBUSY, '')
            try:
                arm()
                raise AssertionError('unsafe retry')
            except ValueError:
                assert write.call_count == (1 if changes else 8)
                assert all(c.args == (src,) for c in write.call_args_list)
        write.reset_mock()
        write.side_effect = OSError(errno.EIO, '')
        try:
            arm()
            raise AssertionError('hardware error ignored')
        except OSError as exc:
            assert exc.errno == errno.EIO and write.call_count == 1


check_group_learning()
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
salt='9'*32
listener='5'*32
tickets=['wired@192.168.20.9@'+listener]
req=asm.request_for(src,True,tickets,salt)
for r in (ack,progress,t,row):
    r['request_id']=req
t['listener_salt']=salt
sent = [dict(x, source=src, request_id=req, arm_id=ack['arm_id']) for x in tx]
seen = [dict(x, source=src, local='192.168.20.9', role='wired',listener=listener,at_ms=5*(i+1))
        for i,x in enumerate(rx)]
seen.append(dict(state='closed',source=src,local='192.168.20.9',role='wired',count=32,
                 elapsed_ms=50000,quiet_ms=49840,listener=listener,arm_ms=400,
                 token=token,request_id=req,arm_id=ack['arm_id']))
result = asm.compare(sent, None, seen, [ack, progress, t])
assert result['arm_id']==ack['arm_id'] and result['request_id']==ack['request_id']
for k in ('arm_id','request_id'):
    other={k:'a'*32}
    for logs,window_rows in (
        ([dict(x,**other) for x in sent], [ack,progress,t]),
        (sent[:-1]+[dict(sent[-1],**other)], [ack,progress,t]),
        (sent,[dict(r,**other) for r in (ack,progress,t)]),
        ([dict(x,source=src) for x in tx],[ack,progress,t])):
        try:
            asm.compare(logs,None,seen,window_rows)
        except ValueError:
            continue
        raise AssertionError('window mix or unbound sender accepted')
for key,bad in (('binding',2**64),('mdb',-1),('index',2**32),('epoch',2**32)):
    changed=dict(binding,**{key:bad})
    try:
        asm.compare(sent,None,seen,[ack,progress,dict(t,before=changed,after=changed)])
    except ValueError:
        continue
    raise AssertionError('impossible stock field accepted')
split=dict(backend=1,armed=1,split=1,restore=1,owned=1,bound=1,source=0xc0a81408,
           mask=0x88000,sp=8,ppe=0,slot=2,error=0,fault=0,epoch=3)
dual=dict(t,before=split,after=split,released=True)
del dual['mode']
dual_req=asm.request_for(src,False,['sfp@192.168.20.10@'+'6'*32,'lan@192.168.20.9@'+listener],salt)
dual_logs=[dict(r,request_id=dual_req) for r in sent]
dual_report=[dict(r,request_id=dual_req) for r in (ack,progress,dual)]
sfp=[dict(r,local='192.168.20.10',role='sfp',listener='6'*32) for r in seen]
lan=[dict(r,role='lan') for r in seen]
sfp[-1]['request_id']=lan[-1]['request_id']=dual_req
both=asm.compare(dual_logs,sfp,lan,dual_report)
assert not both['hardware_fork_verified'] and not both['unicast_verified']
for a,b in ((sfp,sfp),(sfp,lan[:-1]),(sfp,[dict(r,local=sfp[0]['local']) for r in lan]),
            (sfp[:-2]+[sfp[-1]],lan),(sfp,lan[:4]+[lan[3]]+lan[4:])):
    try:
        asm.compare(dual_logs,a,b,dual_report)
    except ValueError:
        continue
    raise AssertionError('incomplete, duplicate or shared endpoint accepted')
for logs in (sfp,lan):
    for idx in range(32):
        for mode in ('loss','duplicate','order','digest','listener'):
            bad=deepcopy(logs)
            if mode=='loss':
                del bad[idx]
            elif mode=='duplicate':
                bad.insert(idx, bad[idx])
            elif mode=='order':
                j=(idx+1)%32
                bad[idx],bad[j]=bad[j],bad[idx]
            elif mode=='listener':
                bad[idx]['listener']='7'*32
            else:
                bad[idx]['sha256']='0'*64
            try:
                asm.compare(dual_logs,bad if logs is sfp else sfp,bad if logs is lan else lan,dual_report)
            except ValueError:
                continue
            raise AssertionError(('bad sequence accepted',idx,mode))
for bad in (dict(request_id='a'*32),dict(arm_id='a'*32),dict(token=token+1),
            dict(arm_ms=50000),dict(arm_ms=True),dict(listener='0'*32)):
    for i in (0,1):
        inputs=deepcopy([sfp,lan])
        inputs[i][-1].update(bad)
        try:
            asm.compare(dual_logs,*inputs,dual_report)
        except ValueError:
            continue
        raise AssertionError(('stale receiver',bad))
for other in ([dict(r,listener='7'*32) for r in seen],
              [dict(r,local='192.168.20.19') for r in seen],
              seen[:1]+[dict(seen[1],at_ms=0)]+seen[2:],
              seen[:-1]+[dict(seen[-1],quiet_ms=510)]):
    try:
        asm.compare(sent,None,other,[ack,progress,t])
    except ValueError:
        continue
    raise AssertionError('unbound trace')
print('PASS 320 dual sequence negatives, 12 stale closes, listener and local clock binding')
print('PASS sender arm/request correlation, 32/64-bit fields, distinct ASM endpoints, no fork claim')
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
t['window']['train_rings'][3] = t['asm_source']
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
def listener_model(mode):
    with tempfile.TemporaryDirectory() as work:
        live=Path(work)/'arm'
        clock=[0]
        records=[]
        if mode=='old':
            live.write_text(json.dumps(ack))
        packets=[(seq.packet(token,i),(src,asm.SPORT)) for i in range(32)]
        def read_datagram(size):
            if packets:
                clock[0]+=5_000_000
                if len(packets)==13 and mode not in ('missing','late'):
                    live.write_text(json.dumps(ack) if mode!='malformed' else '{"state":0,"state":1}')
                return packets.pop(0)
            clock[0]=50_000_000_000
            if mode in ('late','replaced'):
                live.write_text(json.dumps(dict(ack,arm_id='a'*32)))
            raise socket.timeout
        with patch('socket.socket') as make, patch.object(asm,'emit',records.append), \
                patch.object(asm.os,'urandom',return_value=bytes.fromhex(listener)), \
                patch.object(asm.time,'monotonic_ns',lambda:clock[0]):
            make.return_value.__enter__.return_value.recvfrom.side_effect=read_datagram
            asm.receive('192.168.20.9',src,'wired',live)
        return records

records=listener_model('current')
assert records[:-1]==seen[:-1] and records[-1]['count']==32
assert records[-1]['elapsed_ms']==50000 and records[-1]['quiet_ms']==49840
assert asm.compare(sent,None,records,[ack,progress,t])['ordered']
for mode in ('missing','late','replaced','old','malformed'):
    try:
        listener_model(mode)
    except ValueError:
        continue
    raise AssertionError('bad live arm accepted '+mode)
print('PASS actual listener and live arm file, missing, late, changed, stale, malformed, synthetic socket')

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


# Actual sender and compare CLI, with a fake socket and a local control stream.
with tempfile.TemporaryDirectory() as work:
    report=Path(work)/'router'
    txlog=[]
    feed=[dict(state='warmup',source=src,mode='stock'),ack,progress,t]
    with patch('socket.socket') as make, patch.object(asm,'emit',txlog.append), \
         patch('select.select',return_value=([0],[],[])), patch.object(asm.time,'sleep'), \
         patch.object(asm.os,'read',side_effect=[(json.dumps(r)+'\n').encode() for r in feed]):
        sock=make.return_value.__enter__.return_value
        sock.send.side_effect=len
        asm.send(src,report,True)
        assert sock.send.call_count==32 and txlog==sent
    paths=[Path(work)/'tx',Path(work)/'rx',report]
    for path,items in zip(paths,[txlog,seen]):
        path.write_text(''.join(json.dumps(item)+'\n' for item in items))
    cmd=[sys.executable,str(ROOT/'tools/s07/multicast.py'),'compare-stock',*paths]
    assert json.loads(subprocess.check_output(cmd))==asm.compare(sent,None,seen,[ack,progress,t])
    txlog[16]['arm_id']='3'*32
    paths[0].write_text(''.join(json.dumps(item)+'\n' for item in txlog))
    assert subprocess.run(cmd,capture_output=True).returncode!=0
print('PASS stock sender socket model and real compare-stock CLI refuse mixed windows')

# Execute passive router() without a kernel backend. Never enter split mode.
import os
from contextlib import redirect_stdout
from io import StringIO
assert asm.request_for(src,True,tickets,salt)==req
for labels in ([], ['lan@192.168.20.9@'+listener], [tickets[0],tickets[0]],
               ['wired@'+src+'@'+listener], ['wired@192.168.20.9@'+'0'*32]):
    try:
        asm.request_for(src,True,labels,salt)
    except ValueError:
        continue
    raise AssertionError('unusable challenge')
def offline_request(asm_source=None):
    assert os.environ['S07_REQUEST_ID']==req and asm_source==asm.selector(src)
    return {k:v for k,v in t.items() if k not in ('mode','before','after','listener_salt')}
with tempfile.TemporaryDirectory() as work, patch.dict(os.environ), \
     patch.dict(globals(),read_train_rings=None,train_request=offline_request,probe_read=lambda s:None), \
     patch.object(asm.runpy,'run_path',return_value={'train_request':offline_request}), \
     patch.object(asm.os,'geteuid',return_value=0), patch.object(asm.os,'urandom',return_value=bytes.fromhex(salt)), \
     patch.object(asm,'open',create=True,side_effect=lambda name,mode:open(Path(work)/'lock',mode)), \
     patch.object(asm,'get_state',return_value=binding), patch.object(asm,'set_state',side_effect=AssertionError), \
     patch.object(asm,'healthy',return_value='test'), redirect_stdout(StringIO()) as out:
    asm.router(src,True,tickets)
    assert json.loads(out.getvalue().splitlines()[-1])==t
print('PASS stock router request, post-join nonce and independent arm, no forwarding change in model')
