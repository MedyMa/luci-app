#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline receipt accounting for a future isolated unicast lab. Never opens a network device.
Each input is a separate instrument's normalized test-payload log. No packet headers, clients or keys.
Sequence and payload completeness do not identify a path or prove forwarding independence.
"""
import argparse,hashlib,json,re,struct
from pathlib import Path

def need(ok,msg):
    if not ok:raise ValueError(msg)

def unique(pairs):
    d=dict(pairs)
    need(len(d)==len(pairs),'duplicate key')
    return d

def token(value):
    return type(value) is str and re.fullmatch('[a-f0-9]{32}',value) and int(value,16)!=0

def number(n,limit=2**63):
    return type(n) is int and 0<=n<limit

def payload_digest(challenge,seq,size):
    # Dedicated isolated stream only, unrelated to S07 or any firmware ABI.
    h=b'R4U1'+bytes.fromhex(challenge)+struct.pack('!QH',seq,size)
    return hashlib.sha256(h+bytes(size-len(h))).hexdigest()

def validate(plan,traces):
    need(set(plan)=={'challenge','count','size','phase'},'plan fields')
    challenge,n,size,phase=[plan[k] for k in ('challenge','count','size','phase')]
    need(token(challenge) and number(n,65537) and n>=32 and number(size,1401) and size>=32,'limits')
    need(phase in ('control','dual','blocked'),'unknown phase')
    roles=['source','primary']+([] if phase=='control' else ['secondary'])
    need(len(traces)==len(roles),'wrong number of instruments')
    devices=set()
    hashes=set()
    out={}
    expected=[payload_digest(challenge,i,size) for i in range(n)]
    for role,t in zip(roles,traces):
        need(type(t) is dict and set(t)=={'role','capture_id','raw_sha256','challenge','phase',
            'start_ns','end_ns','capture_drops','closed','rows'},'capture fields')
        need(t['role']==role and t['challenge']==challenge and t['phase']==phase,'wrong role/round')
        ident=t['capture_id']
        digest=t['raw_sha256']
        need(token(ident) and ident not in devices and type(digest) is str and
             re.fullmatch('[a-f0-9]{64}',digest) and int(digest,16) and digest not in hashes,'reused capture')
        devices.add(ident);hashes.add(digest)
        need(t['closed'] is True and number(t['capture_drops']) and t['capture_drops']==0,'instrument gap')
        start,end=t['start_ns'],t['end_ns']
        need(number(start) and number(end) and start<end,'invalid local interval')
        rows=t['rows']
        need(type(rows) is list and len(rows)<=n,'excess or missing list')
        last=-1
        stamp=start
        gaps=[]
        for row in rows:
            need(type(row) is list and len(row)==3,'row shape')
            i,ns,d=row
            need(number(i,n) and i>last and d==expected[i],'bad payload, replay or order')
            need(number(ns) and stamp<=ns<=end,'local timestamp')
            if last>=0:gaps.append(ns-stamp)
            stamp,last=ns,i
        if role!='secondary' or phase!='blocked':
            need(len(rows)==n,'loss on required path')
        # Only local inter-arrival statistics. No subtraction of independent clocks.
        out[role]=dict(rows=len(rows),missing=n-len(rows),payload_bytes=size*len(rows),
                       max_gap_ns=max(gaps,default=None),span_ns=stamp-rows[0][1] if rows else None)
    return dict(phase=phase,counts=out,ordered_primary_complete=True,
                secondary_complete=out['secondary']['missing']==0 if 'secondary' in out else None,
                hardware_fork_verified=False,original_unaffected_verified=False,
                provenance_authenticated=False,latency_verified=False,gate='instrument review required')

def read(path):
    with open(path, 'rb') as stream:
        line = stream.read(4097)
    need(0 < len(line) <= 4096, 'invalid plan')
    return json.loads(line, object_pairs_hook=unique)


def instrument(path):
    """Read only a dedicated test-payload export, in instrument order."""
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        def record():
            line = stream.readline(4097)
            need(line.endswith(b'\n') and len(line) <= 4096, 'truncated or oversized record')
            digest.update(line)
            value = json.loads(line, object_pairs_hook=unique)
            need(type(value) is dict, 'missing field names')
            return value

        trace = record()
        need(set(trace) == {'role', 'phase', 'challenge', 'capture_id', 'start_ns'}, 'header')
        rows = []
        while True:
            row = record()
            if 'closed' in row:
                need(set(row) == {'end_ns', 'capture_drops', 'closed', 'count'}
                     and number(row['count'], 65537) and row.pop('count') == len(rows)
                     and not stream.read(1), 'invalid end record')
                trace.update(row)
                break
            need(len(rows) < 65536 and set(row) == {'mono_ns', 'payload_hex'}, 'sample fields')
            raw = row['payload_hex']
            need(type(raw) is str and re.fullmatch('[0-9a-f]{64,2800}', raw), 'invalid payload')
            packet = bytes.fromhex(raw)
            need(packet[:4] == b'R4U1', 'wrong test stream')
            seq, size = struct.unpack_from('!QH', packet, 20)
            need(size == len(packet) and packet[4:20].hex() == trace['challenge'], 'mixed challenge or length')
            rows.append([seq, row['mono_ns'], hashlib.sha256(packet).hexdigest()])
        trace.update(rows=rows, raw_sha256=digest.hexdigest())
        return trace


def compare(plan, instruments):
    need(type(plan) is dict and len(instruments) in (2, 3), 'invalid inputs')
    traces = [instrument(p) for p in instruments]
    result = validate(plan, traces)
    result['input_sha256'] = {t['role']: t['raw_sha256'] for t in traces}
    result['challenge'] = plan['challenge']
    return result


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('plan', type=Path)
    cli.add_argument('instruments', type=Path, nargs='+')
    args = cli.parse_args()
    try:
        print(json.dumps(compare(read(args.plan), args.instruments)))
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise SystemExit('incomplete or rejected evidence: ' + type(error).__name__)
