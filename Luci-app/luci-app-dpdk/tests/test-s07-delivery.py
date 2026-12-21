# SPDX-License-Identifier: GPL-2.0-only
"""Synthetic offline fixture, no socket or real packet input."""
from copy import deepcopy
import hashlib,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'/'s07'))
from check_delivery import validate,unique
def reject(p,t):
    try: validate(p,t)
    except ValueError: return
    raise AssertionError('accepted invalid instrument fixture')
p=dict(phase='dual',challenge='1'*32,count=32,size=120)
def payload(i,token):
    # Independent construction of the normalized UDP payload.
    raw=b'R4U1'+bytes.fromhex(token)+i.to_bytes(8,'big')+b'\0x'+bytes(90)
    return hashlib.sha256(raw).hexdigest()
t=[]
for j,role in enumerate(['source','primary','secondary'],1):
    start=100000*(4-j)
    t.append(dict(role=role,capture_id=str(j)*32,raw_sha256=str(j)*64,challenge=p['challenge'],
        phase='dual',start_ns=start,end_ns=start+500,capture_drops=0,closed=True,
        rows=[[i,start+i+1,payload(i,p['challenge'])] for i in range(32)]))
a=validate(p,t)
assert a['ordered_primary_complete'] and a['secondary_complete']
assert not any(a[k] for k in ('hardware_fork_verified','original_unaffected_verified','latency_verified','provenance_authenticated'))
assert validate(dict(p,phase='control'),[dict(x,phase='control') for x in t[:2]])['secondary_complete'] is None
print('PASS synthetic control and dual, independent clock origins, zero hardware/latency claims')
for side in range(3):
    for i in range(32):
        for op in range(5):
            copy=deepcopy(t)
            rows=copy[side]['rows']
            if op==0:rows.pop(i)
            elif op==1:rows[i]=rows[(i+1)%32]
            elif op==2:rows[i],rows[(i+1)%32]=rows[(i+1)%32],rows[i]
            elif op==3:rows[i][2]=payload(i,'2'*32)
            else:rows[i][1]=0
            reject(p,copy)
print('PASS 480 negatives across sender, primary and secondary: loss, duplicate, reorder, old payload under new header, clock reversal')
for k,v in [('closed',1),('capture_drops',1),('capture_drops',False),('phase','control'),
            ('challenge','2'*32),('capture_id','1'*32),('raw_sha256','1'*64),('role','primary')]:
    copy=deepcopy(t)
    copy[2][k]=v
    reject(p,copy)
reject(p,t[:2])
blocked=[dict(x,phase='blocked') for x in t]
blocked[2]['rows']=blocked[2]['rows'][::2]
pb=dict(p,phase='blocked')
r=validate(pb,blocked)
assert r['counts']['secondary']['missing']==16 and not r['secondary_complete']
for i in range(32):
    c=deepcopy(blocked);c[1]['rows'].pop(i);reject(pb,c)
try:unique([('x',0),('x',1)])
except ValueError:pass
else:raise AssertionError
print('PASS 42 negatives: reused/relabelled records, instrument gaps, missing sink, duplicate fields, every primary loss under stalled secondary')
print('PASS synthetic blocked phase reports exactly 16 secondary gaps; no physical stall exercised')

import json
import tempfile
from check_delivery import compare


def line(row):
    return (json.dumps(row) + '\n').encode()


def log(trace):
    records = [line({key:trace[key] for key in ('role','phase','challenge','capture_id','start_ns')})]
    for seq,ns,digest in trace['rows']:
        data = b'R4U1'+bytes.fromhex(trace['challenge'])+seq.to_bytes(8,'big')+b'\0x'+bytes(90)
        assert hashlib.sha256(data).hexdigest() == digest
        records.append(line(dict(mono_ns=ns, payload_hex=data.hex())))
    records.append(line(dict(end_ns=trace['end_ns'], closed=True, capture_drops=0, count=len(trace['rows']))))
    return b''.join(records)


with tempfile.TemporaryDirectory() as tmp:
    files = [Path(tmp, item['role']) for item in t]
    raw = list(map(log, t))
    for file, data in zip(files, raw):
        file.write_bytes(data)
    result = compare(p, files)
    assert result['secondary_complete'] and not result['original_unaffected_verified']
    assert not result['hardware_fork_verified']
    assert [hashlib.sha256(x).hexdigest() for x in raw] == list(result['input_sha256'].values())
    for pos, file in enumerate(files):
        x = raw[pos]
        rows = x.splitlines(keepends=True)
        for y in (x[:-1], x + b'\n', x.replace(b'"closed": true', b'"closed": false'),
                  x.replace(b'"count": 32', b'"count": 33'),
                  x.replace(b'"capture_drops": 0', b'"capture_drops": 1'),
                  x.replace(b'"mono_ns":', b'"mono_ns": 1,"mono_ns":', 1),
                  x.replace(b'52345531', b'52345532', 1),
                  x.replace(b'52345531' + b'11'*16, b'52345531' + b'22'*16, 1),
                  x.replace(b'0078', b'0079', 1),
                  x.replace(b'0000"', b'0001"', 1),
                  b''.join(rows[:1]+rows[2:3]+rows[1:2]+rows[3:]),
                  b'0'*4096+b'\n'):
            assert x != y
            file.write_bytes(y)
            try:
                compare(p,files)
            except ValueError:
                continue
            raise AssertionError('invalid instrument record')
        file.write_bytes(x)
    print('PASS exact instrument bytes, three SHA256 digests, 36 raw log negatives')
