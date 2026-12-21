#!/usr/bin/env python3
"""Replay attribution scans locally without rpcd or conntrack."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'root/usr/share/traffic'))
import window

def scan(end, tick, data, now=None, **extra):
    Path('conntrack.json').write_text(json.dumps(dict(sampled_at=end, sample_mono_ms=tick,
        interval_ms=10000, available=True, closed_coverage='complete', counter_coverage='lifetime', **extra)))
    Path('window.tsv').write_text(data)
    with patch.object(window.time,'time',return_value=end if now is None else now):
        window.publish('auto',10)
    return json.loads(Path('window.json').read_text())

def item(i):
    return f'192.0.2.1\ttcp\tapp\tApp{i}\t\tlocal\t2\t3\n'

with tempfile.TemporaryDirectory() as d, patch.object(window.unifi,'load',return_value=({},{})):
    os.chdir(d)
    Path('devices.tsv').write_text('192.0.2.1\t02:00:00:00:00:01\tLaptop\t1\n')
    Path('epoch').write_text('A')
    good=item(0)+'#totals\t2\t3\n'
    assert scan(100,10000,good)['coverage']=='unavailable'
    first=scan(110,20000,good)
    assert first['coverage']=='observed' and first['rows'][0]['device']=='Laptop'
    assert scan(110,20000,good)==first
    many=''.join(item(i) for i in range(50))+'-\t-\toverflow\t-\t-\t-\t7\t9\n#totals\t107\t159\n'
    full=scan(120,30000,many)
    assert full['coverage']=='limited' and len(full['rows'])==49
    assert full['rows'][-1]==dict(evidence='overflow',up=11,down=15)
    Path('epoch').write_text('B')
    assert scan(130,40000,good)['rows'][0]['mac'] is None
    assert scan(125,50000,good)['coverage']=='unavailable'
    assert scan(225,60000,good)['coverage']=='unavailable'
    assert scan(235,5000,good)['coverage']=='unavailable'
    assert scan(245,15000,good)['coverage']=='observed'
    for data,tick,now in [(item(0),25000,255),(good[:-1],25000,255),
                          (good+good,25000,255),(item(0)+'#totals\t3\t2\n',25000,255),
                          (good,None,255),(good,25000,254),(good,25000,315)]:
        state=Path('window.state').read_bytes()
        try:
            scan(255,tick,data,now)
        except ValueError:
            Path('window.state').write_bytes(state)
            continue
        raise AssertionError('accepted invalid scan')
    print('PASS scan replay, epoch, 50 groups, overflow, directional totals, time jumps, recovery and truncation')

    # Two clients with asymmetric byte counts and overlapping applications.
    Path('devices.tsv').write_text(Path('devices.tsv').read_text()+
        '192.0.2.2\t02:00:00:00:00:02\tWired\t0\n')
    scan(255,25000,good)
    second=item(0).replace('192.0.2.1','192.0.2.2').replace('2\t3\n','7\t13\n')
    udp=second.replace('tcp','udp').replace('7\t13\n','11\t19\n')
    data=item(0)*2+second+udp+'#totals\t22\t38\n'
    mixed=scan(265,35000,data)
    assert mixed['coverage']=='observed' and len(mixed['rows'])==3
    assert {(r['device'],r['wifi'],r['protocol']):(r['up'],r['down']) for r in mixed['rows']}=={
        ('Laptop',True,'TCP'):(4,6), ('Wired',False,'TCP'):(7,13), ('Wired',False,'UDP'):(11,19)}
    Path('devices.tsv').write_text(Path('devices.tsv').read_text().replace('00:02\tWired','00:03\tWired'))
    changed=scan(275,45000,data)
    assert sum(r['up'] for r in changed['rows'] if r['mac'] is None)==18
    assert sum(r['down'] for r in changed['rows'] if r['mac'] is None)==32
    assert changed['up']==22 and changed['down']==38
    print('PASS client, protocol, direction, merged rows and reassigned IP')

    ledger=dict(observed_bytes=925,client_bytes=5,router_bytes=460,unknown_bytes=460,
                unknown_orig=120,unknown_reply=340,coverage='partial')
    partial=scan(285,55000,good,attribution=ledger)
    assert partial['coverage']=='limited' and partial['attribution']==ledger
    assert partial['up']==2 and partial['down']==3
    assert scan(285,55000,good,attribution=ledger)==partial
    recovered=scan(295,65000,good,attribution=dict(ledger,observed_bytes=465,
        unknown_bytes=0,unknown_orig=0,unknown_reply=0,coverage='classified'))
    assert recovered['coverage']=='observed' and recovered['attribution']['unknown_bytes']==0
    for edit in (dict(coverage='classified'),dict(observed_bytes=926),dict(unknown_orig=121),dict(unknown_reply=-1),
                 dict(unknown_bytes=True),dict(client_bytes=4,observed_bytes=924)):
        state=Path('window.state').read_bytes()
        try:
            scan(305,75000,good,attribution=dict(ledger,**edit))
        except ValueError:
            Path('window.state').write_bytes(state)
            continue
        raise AssertionError('accepted invalid CT attribution')
    print('PASS unknown CT bytes, client subset, replay, recovery, legacy and invalid ledgers')
