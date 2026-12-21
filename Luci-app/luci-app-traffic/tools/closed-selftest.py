#!/usr/bin/env python3
"""Exercise live -> final joins in the actual collector, including older kernels."""
from pathlib import Path
import json
import os
import subprocess
import tempfile

src = Path(os.environ.get('TRAFFIC_SRC', Path(__file__).resolve().parents[1]/'root/usr/share/traffic')).resolve()


def scan(work, tick, live='', tail=(), count=None):
    if count is None:
        count = len(tail)
    header = f'schema=1 sequence={count} capacity=2048 scope=init_net unit=ct_lifetime gaps=0\n'
    (work/'active').write_text(live)
    (work/'closed').write_text(header + ''.join(tail))
    (work/'delta').write_text('')
    args = ['awk']
    for var in ('lan4=10.0.0.', 'lan6=2001:db8:1::/64', 'state=state', 'delta=delta', 'newst=next', 'status=meta',
                'poll_interval=10', 'contiguous=1', f'mono={tick*10000}', 'at=100'):
        args.extend(['-v', var])
    subprocess.run(args+['-f',src/'lan6.awk','-f',src/'connections.awk','active','closed'],
                   check=True,cwd=work,stdout=subprocess.DEVNULL)
    (work/'next').replace(work/'state')
    return json.loads((work/'meta').read_text()), (work/'delta').read_text()


def row(proto, num, n, a, b, zone=0, seq=None, ip='10.0.0.1'):
    family, peer = 'ipv4 2', '192.0.2.1'
    if num == 58:
        family, ip, peer = 'ipv6 10', '2001:db8:1::7', '2001:db8:2::8'
    ports = ' sport=4000 dport=80' if num in (6,17,33,132,136) else ''
    marker = f'zone-orig={zone}' if zone else ''
    if seq:
        marker = f'zone={zone} closed_seq={seq} closed_mono_ms=20000'
        if num not in (6,17):
            proto, ports = 'unknown', ''
    return (f'{family} {proto} {num} 0 src={ip} dst={peer}{ports} src={peer} dst={ip} '
            f'traffic_id={n} packets_total=1 bytes_total={a} packets_total=1 bytes_total={b} {marker}\n')


def run():
    for proto, num in [('icmp',1),('icmpv6',58),('gre',47),('sctp',132),('udplite',136),
                       ('dccp',33),('tcp',6),('udp',17),('unknown',99)]:
        for same_scan in (True,False):
            with tempfile.TemporaryDirectory() as temp:
                w=Path(temp)
                (w/'state').touch()
                scan(w,1)
                active=row(proto,num,1,120,340,9)
                if not same_scan:
                    assert scan(w,2,active)[0]['attribution']['observed_bytes']==460
                    active=''
                last=row(proto,num,1,130,355,9,1)
                meta,delta=scan(w,3,active,[last])
                assert meta['attribution']['observed_bytes']==(485 if same_scan else 25),(proto,meta)
                assert len(delta.splitlines())==1 and '|'+proto+'|' in delta and '|z:9|id:1' in delta,delta
                assert not meta['active_connections'] and '|id:1' not in (w/'state').read_text()
                assert scan(w,4,tail=[last])[1]==''
                other=row(proto,num,2,120,340,9,2)
                assert scan(w,5,tail=[last,other])[0]['attribution']['observed_bytes']==460
        print('PASS',proto,'same scan, delayed terminal, cursor replay, reused tuple')
    with tempfile.TemporaryDirectory() as temp:
        w=Path(temp)
        (w/'state').touch()
        scan(w,1,row('icmp',1,1,120,120)+row('icmp',1,2,120,120))
        tail=[row('icmp',1,i,120,120,seq=i) for i in (1,2)]
        assert scan(w,2,tail=tail)[0]['attribution']['observed_bytes']==0
        scan(w,3,row('tcp',6,3,120,340),tail)
        meta,delta=scan(w,4,row('tcp',6,3,130,355,7),tail)
        assert meta['attribution']['observed_bytes']==25 and '|z:7|id:3' in delta
        assert '|z:0|id:3' not in (w/'state').read_text()
        print('PASS prior zone-orig baseline carries by exact lifetime')
        print('PASS loopback regression: 480 B already seen, terminal 0 B')


if __name__=='__main__':
    run()
