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


def legacy(w, proto, num, ident, *, tags=''):
    # Older schema-2 collectors ignored zone-orig and had no zone marker.
    (w/'state').write_text('')
    first = row(proto, num, ident, 120, 340, 9).replace('zone-orig=9', tags)
    assert scan(w, 1, first)[0]['attribution']['observed_bytes'] == 460
    state = (w/'state').read_text().replace('\t\tz0\n', '\n').replace('\tz0\n', '\n')
    state = '\n'.join('\t'.join(line.split('\t')[:9]).rstrip('\t') if '|id:' in line else line
                      for line in state.splitlines()) + '\n'
    assert '|z:0|id:' in state
    (w/'state').write_text(state)
    return state


def migration_tests(w):
    ident = 2**60 + 1
    for proto, num in [('tcp',6), ('sctp',132), ('icmp',1), ('icmpv6',58),
                       ('udp',17), ('dccp',33), ('udplite',136), ('gre',47), ('esp',50), ('ah',51),
                       ('unknown',99), ('unknown',50), ('unknown',255), ('unknown',0)]:
        end = row(proto, num, ident, 130, 355, 9, 1)
        for live in ['', row(proto, num, ident, 124, 350, 9)]:
            legacy(w, proto, num, ident)
            # An empty poll may intervene before the first sighting.
            assert scan(w, 2)[1] == ''
            m,d = scan(w, 3, live, [end])
            assert d.endswith(f'|z:9|id:{ident}\t10\t15\n') and f'|{proto}|' in d, d
            if num in (6,17,33,132,136):
                assert '|4000|192.0.2.1|80|' in d
            assert m['attribution']['observed_bytes'] == 25 and not m['active_connections']
            assert '|id:' not in (w/'state').read_text()
            assert scan(w, 4, tail=[end])[1] == ''
        legacy(w, proto, num, ident)
        assert scan(w, 2, tail=[row(proto,num,ident+1,130,355,9,1)])[0]['attribution']['observed_bytes'] == 485
        print('PASS legacy', proto, 'terminal only, intervening gap, live+end, replay, distinct u64 id')

    # Numeric protocol is retained in private state, never guessed from a port.
    for name,num in [('unknown',99), ('unknown',50), ('esp',50), ('ah',51), ('custom',253)]:
        (w/'state').write_text('')
        scan(w,1,row(name,num,ident,120,340,9))
        prior = (w/'state').read_text()
        if name in ('unknown','custom'):
            assert f'\tp:{num}\n' in prior
        _,d = scan(w,2,tail=[row(name,num,ident,130,355,9,1)])
        assert d.endswith('\t10\t15\n') and f'|{name}|' in d
    print('PASS generic numeric protocol survives a same-zone delayed terminal')

    def missing(state, final):
        (w/'state').write_text(state)
        try:
            scan(w,2,tail=[final])
        except subprocess.CalledProcessError as err:
            assert err.returncode==2 and (w/'state').read_text()==state
            assert not (w/'delta').read_text() and not json.loads((w/'meta').read_text())['available']
        else:
            raise AssertionError('unproven protocol accepted')

    old = legacy(w,'unknown',99,ident)
    final = row('unknown',99,ident,130,355,9,1)
    for token in ('-1','256','09','1e2','not-a-number','6'):
        missing(old,final.replace('unknown 99 ',f'unknown {token} '))
    missing(old,final.replace('zone=9 ',''))
    missing(old,final.replace('bytes_total=', 'bytes='))
    missing(old,final.replace(f'traffic_id={ident}', 'traffic_id=001'))
    missing(old,final.replace('src=10.0.0.1','src=10.0.0.1 sport=5'))
    missing(old,final.replace(f'traffic_id={ident}', 'traffic_id=0'))
    missing(old.replace('|unknown|','|other|'),final)
    missing(old.replace('total:total\n','total:total\t\t\tp:50\n'),final)
    (w/'state').write_text(old)
    assert scan(w,2,tail=[final])[0]['attribution']['observed_bytes']==25
    print('PASS generic conflict, unknown legacy label, malformed number and missing lifetime leave cursor intact')

    # An actual observed zero, including reply-only zones, is not a legacy alias.
    for marker in ['zone=0', 'zone-reply=9', 'zone-orig=8']:
        (w/'state').write_text('')
        scan(w,1,row('tcp',6,1,120,340,9).replace('zone-orig=9',marker))
        m,_ = scan(w,2,tail=[row('tcp',6,1,130,355,9,1)])
        assert m['attribution']['observed_bytes']==485 and '|id:1' in (w/'state').read_text()
    for end in [row('tcp',6,1,130,355,9,1,ip='10.0.0.2'),
                row('tcp',6,1,130,355,9,1).replace('=4000','=4444'),
                row('udp',17,1,130,355,9,1), row('icmp',1,1,130,355,9,1)]:
        legacy(w,'tcp',6,1)
        assert scan(w,2,tail=[end])[0]['attribution']['observed_bytes']==485
        assert '|z:0|id:1' in (w/'state').read_text()
    legacy(w,'sctp',132,1)
    m,d=scan(w,2,tail=[row('dccp',33,1,130,355,9,1)])
    assert m['attribution']['observed_bytes']==485 and '|unknown|' in d
    print('PASS true zero, reply-only, other zone, changed address, port and protocol')

    old = legacy(w,'tcp',6,1)
    record = next(line for line in old.splitlines() if '|id:' in line)
    both = old + record.replace('|z:0|','|z:9|').replace('\t120\t340\t','\t125\t320\t') + '\n'
    (w/'state').write_text(both)
    m,d = scan(w,2,tail=[row('tcp',6,1,130,355,9,1)])
    assert d.endswith('\t5\t15\n') and m['attribution']['observed_bytes']==20
    assert '|id:' not in (w/'state').read_text()
    print('PASS mixed downgrade baselines use directional high water and retire together')

    old = legacy(w,'sctp',132,1)
    record = next(line for line in old.splitlines() if '|id:' in line)
    tail = row('sctp',132,1,130,355,9,1)
    for state,closed in [(old+record.replace('|4000|','|4001|')+'\n', tail),
                         (old,tail.rstrip()+' traffic_id=1\n'),(old,tail.rstrip()+' zone=9\n')]:
        (w/'state').write_text(state)
        try:
            scan(w,2,tail=[closed])
        except subprocess.CalledProcessError as err:
            assert err.returncode == 2 and (w/'state').read_text()==state
            assert not json.loads((w/'meta').read_text())['available'] and not (w/'delta').read_text()
        else:
            raise AssertionError('ambiguous identity accepted')
    print('PASS ambiguous old key, duplicate lifetime or zone do not commit a scan')


def run():
    with tempfile.TemporaryDirectory() as temp:
        migration_tests(Path(temp))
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
        legacy(w,'tcp',6,3)
        tail=[]
        meta,delta=scan(w,4,row('tcp',6,3,130,355,7),tail)
        assert meta['attribution']['observed_bytes']==25 and '|z:7|id:3' in delta
        assert '|z:0|id:3' not in (w/'state').read_text()
        print('PASS prior zone-orig baseline carries by exact lifetime')
        print('PASS loopback regression: 480 B already seen, terminal 0 B')


if __name__=='__main__':
    run()
