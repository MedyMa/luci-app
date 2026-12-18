#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Standard BPI-R4 only. Run only on an isolated test bridge. No flash or service change."""
import argparse
import fcntl
import ipaddress
import json
import os
import runpy
import sys
import time

GROUP = '239.255.79.88'
SPORT, DPORT = 47987, 47988
PARAM = '/sys/module/mtkhnat/parameters/wdma_tdma_mcast'
RPC = '/usr/libexec/rpcd/luci.dpdk'


def check(value, msg):
    if not value:
        raise ValueError(msg)


def address(value):
    ip = ipaddress.IPv4Address(value)
    check(any(ip in ipaddress.ip_network(net) for net in
              ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')),
          'Use a LAN interface IPv4 address')
    return str(ip)


def emit(obj):
    print(json.dumps(obj, separators=(',', ':')), flush=True)


def get_state():
    with open(PARAM, encoding='ascii') as f:
        items = dict(pair.split('=') for pair in f.read(1024).split())
    check(items.get('backend') == '1', 'no live NPU multicast provider')
    return {k:int(v,16 if k in ('mask','source') else 10) for k,v in items.items()}


def set_state(value):
    with open(PARAM,'w',encoding='ascii') as f:
        f.write(value+'\n')


def healthy(rpc, session=None):
    mode,pid = rpc['service']()
    r = rpc['current_sample'](pid) if mode == 'monitor' else None
    check(r and r['source'] in ('lan','wan') and 0 <= r['age_ms'] < 5000,
          'need fresh LAN/WAN monitor window')
    stats = r['stats']
    cur = stats.get('ps_session')
    load = stats.get('npu_milli')
    rx = stats.get('tdma_rx') or {}
    check(cur and (session is None or session == cur) and
          type(load) is int and 0 <= load < 95000 and rx.get('generation') and
          rx.get('stride',1) == 1 and stats.get('rx_observer') in ('idle','sampled')
          and not rpc['pair_active']() and not rpc['dma_reserved'](),
          'session, load, port ownership or TDMA observer unavailable')
    return cur


def plan(row, src):
    check(all(row[k] == 1 for k in ('backend','armed','split','restore','owned','bound')) and
          row['source'] == int(ipaddress.IPv4Address(src)) and
          row['mask'] in (0x88000,0xc0000) and row['sp'] in (8,9,13) and
          0 <= row['ppe'] <= 2 and 0 <= row['slot'] and not row['error'] and
          not row['fault'] and row['epoch']>0, 'no stable dual destination FOE')


def selector(src):
    return int.from_bytes(ipaddress.IPv4Address(src).packed, 'little')


def ordinary(state):
    check(state['backend']==1 and not any(state[k] for k in
          ('armed','owned','fault','split','restore','bound')), 'split not idle')


def stock_binding(state,src):
    ordinary(state)
    check(all(type(state.get(k)) is int for k in ('stock','ingress','target','sender',
          'members','engine','index','binding','mdb','epoch')) and
          state['stock']==state['members']==1 and state['ingress'] in (8,9,13) and
          state['sender']==int(ipaddress.IPv4Address(src)) and state['target']==10 and
          0 <= state['engine'] <= 2 and state['index']>=0 and state['binding']>0,
          'no single-listener WDMA to TDMA binding for this source')


def router(src, passive=False):
    check(os.geteuid()==0, 'root required')
    rpc=runpy.run_path(RPC)['train_request'].__globals__
    if 'asm_source' not in rpc['train_request'].__code__.co_varnames:
        raise ValueError('requires DPDK r49 and NPU r45')
    os.environ['S07_REQUEST_ID'] = os.urandom(16).hex()
    with open('/var/lock/wdma-tdma-mcast.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        session=healthy(rpc)
        now=rpc['live_load']()
        check(type(now) is int and 0 <= now < 95000,'NPU load unknown or high')
        if not passive:
            check(rpc['probe_gate'](rpc['current_sample'](rpc['service']()[1]),rpc['ppe_snapshot']())=='ready',
                  'PPE unavailable, busy, quarantined or high load')
        job=rpc['probe_read'](session)
        check(not job or job['state'] not in ('running','queued'),'diagnostic busy')
        old=get_state()
        check(not any(old[k] for k in ('armed','owned','fault','split','restore')),'session active or fault')
        if passive:
            # Use only ordinary MDB membership and the normal stock consumer.
            # Do not reserve PPE slots or change the global PPSE mapping.
            ordinary(old)
            check('stock' in old, 'requires HNAT stock binding readback')
            emit(dict(state='warmup',source=src,mode='stock'))
            until=time.monotonic()+6
            while True:
                before=get_state()
                ordinary(before)
                check(old['epoch']==before['epoch'], 'split changed during warmup')
                if before.get('stock') and before.get('sender')==int(ipaddress.IPv4Address(src)):
                    break
                check(time.monotonic()<until,'no live WDMA to TDMA binding during warmup')
                time.sleep(.05)
            stock_binding(before,src)
            healthy(rpc,session)
            result=rpc['train_request'](asm_source=selector(src))
            check(result.get('asm_source')==selector(src),'not an ASM observation')
            healthy(rpc,session)
            end=get_state()
            stock_binding(end,src)
            check(before==end,'stock binding changed during measurement')
            emit(dict(result,mode='stock',before=before,after=end))
            return
        set_state(src)
        try:
            until=time.monotonic()+6
            while True:
                state=get_state()
                check(state['armed'] and not state['error'] and time.monotonic()<until,
                      'NPU group split failed or timed out: '+str(state))
                if state['split']:
                    break
                time.sleep(.05)
            # Tell sender to warm up its one Wi-Fi socket on the exact tuple.
            emit(dict(state='warmup',source=src))
            until=time.monotonic()+6
            while True:
                state=get_state()
                check(time.monotonic()<until and state['armed'] and not state['error'],
                      'WDMA binding unavailable: '+str(state))
                if state['bound']:
                    break
                time.sleep(.05)
            plan(state,src)
            healthy(rpc,session)
            # Existing monitor owns the sole RX FD. Prints ARMED once the actual
            # 1:1 window has opened and a fresh load check has succeeded.
            result=rpc['train_request'](asm_source=selector(src))
            check(result.get('asm_source')==selector(src),'not an ASM observation')
            healthy(rpc,session)
            end=get_state()
            plan(end,src)
            check(state==end,'descriptor changed during measurement')
        finally:
            set_state('off')
            until=time.monotonic()+3
            while True:
                final=get_state()
                check(not final['fault'] and time.monotonic()<until,'check cleanup: '+str(final))
                if not any(final[k] for k in ('armed','owned','split','restore')):
                    break
                time.sleep(.05)
        emit(dict(result, before=state, after=end, released=True))


def send(src,path,passive=False):
    import sequence as train
    import socket
    import select
    with open(path,'x',encoding='utf8') as report, socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind((src,SPORT))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(src))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,8)
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_LOOP,0)
        sock.connect((GROUP,DPORT))
        # Unbuffered reads prevent select() from overlooking a buffered line.
        buf=b''
        def line(deadline, warm=False):
            nonlocal buf
            while b'\n' not in buf:
                check(time.monotonic()<deadline,'router timed out')
                if select.select([0],[],[],.01 if warm else .5)[0]:
                    chunk=os.read(0,4096)
                    check(chunk and len(buf)<8192,'router disconnected or invalid response')
                    buf+=chunk
                elif warm:
                    sock.send(b'WARM'+bytes(60))
            raw,buf=buf.split(b'\n',1)
            return json.loads(raw)
        ready=dict(state='warmup',source=src)
        if passive:
            ready['mode']='stock'
        check(line(time.monotonic()+15)==ready, 'wrong source or no arm')
        ack=line(time.monotonic()+14,True)
        check(ack['state']=='armed' and type(ack['token']) is int and 0<ack['token']<2**32,
              'invalid arm')
        print(json.dumps(ack),file=report,flush=True)
        for seq in range(32):
            data=train.packet(ack['token'],seq)
            check(sock.send(data)==len(data),'UDP send failed')
            emit(dict(train.receipt(ack['token'],seq,data,'tx'),source=src))
            time.sleep(.005)
        progress=line(time.monotonic()+15)
        check(progress.get('state')=='rx-progress', 'no independent RX progress')
        print(json.dumps(progress),file=report,flush=True)
        row=line(time.monotonic()+4)
        check(row['token']==ack['token'], 'wrong seal')
        if passive:
            check(row.get('mode')=='stock' and 'released' not in row,'wrong route mode')
        else:
            check(row['released'] is True and 'mode' not in row,'wrong mode or no cleanup')
        print(json.dumps(row),file=report,flush=True)


def receive(local,src,role):
    import sequence as train
    import socket
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind((GROUP,DPORT))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(GROUP)+socket.inet_aton(local))
        end=time.monotonic()+50
        while time.monotonic()<end:
            sock.settimeout(max(.01,end-time.monotonic()))
            try:
                data,peer=sock.recvfrom(2048)
            except socket.timeout:
                return
            if peer!=(src,SPORT) or data==b'WARM'+bytes(60):
                continue
            item=train.decode(data)
            check(item,'malformed datagram on controlled flow')
            emit(dict(train.receipt(*item,data,'rx'),source=src,local=local,role=role))


def compare(sent,sfp,lan,report):
    import sequence as train
    check(len(report)==3 and len(sent)==32,'missing sender or router record')
    src=address(sent[0]['source'])
    ack,progress,row=report
    check(type(row.get('asm_source')) is int and ack.get('state')=='armed' and progress.get('state')=='rx-progress' and
          row.get('state')=='seen' and row.get('asm_source')==selector(src) and
          train.window_status(ack,progress,row,ack.get('request_id'))=='matched',
          'wrong source or RX generation')
    token=row['token']
    check(type(token) is int and 0<token<2**32 and
          all(type(row.get(k)) is int for k in ('generation','marked','up','down','peer',
               'unique','duplicates','corrupt','wdma','tdma','attempts')) and
          32<=row['wdma']<=row['tdma']<=row['attempts']<=2048 and
          row['marked']==row['unique']==32 and row['up']==0xffffffff and
          not (row['down'] or row['peer'] or row['corrupt'] or row['duplicates']),
          'not a complete WDMA ingress sequence')
    # Untagged Ethernet + IPv4 + UDP. Ignore padding only beyond the IP length.
    extent=sum(42+len(train.packet(token,i)) for i in range(32))
    window=row.get('window') or {}
    copies=window.get('asm_copy') or {}
    check(not any(window.get(k) for k in ('partial','rejected','limit_rings','unchecked_moved')) and
          'unicast_copy' not in window and copies.get('frames')==32 and
          type(copies.get('bytes')) is int and extent<=copies['bytes']<=1600*32,
          'missing or inconsistent multicast copy totals')
    def ordered(rows,side):
        return len(rows)==32 and all(type(r.get('seq')) is int and
            {k:r.get(k) for k in ('token','seq','side','size','sha256')}==
            train.receipt(token,i,train.packet(token,i),side) for i,r in enumerate(rows))
    check(ordered(sent,'tx'),'incorrect sender sequence')
    rings=window.get('rings')
    if rings is not None:
        check(all(type(rings[k]) is int and 0<=rings[k]<16
                  for k in ('frames','wdma','copies','marked','crx','drx')) and
              rings['marked'] and rings['copies']==rings['marked'] and
              not (rings['copies'] & ~rings['wdma'] or rings['wdma'] & ~rings['frames']),
              'inconsistent ASM receipt masks')
    if sfp is None:
        check(row.get('mode')=='stock' and 'released' not in row, 'split result in stock test')
        stock_binding(row['before'],src)
        check(row['before']==row['after'], 'stock binding changed')
        check(rings is not None, 'missing per-ring WDMA and TDMA evidence')
        targets=[('wired',lan)]
    else:
        plan(row['before'],src)
        check('mode' not in row and row['before']==row['after'] and row['released'] is True,
              'flow changed or not released')
        targets=[('sfp',sfp),('lan',lan)]
    seen={src}
    for role,rows in targets:
        check(all(r['source']==src for r in sent+rows),'sender changed')
        check(rows and all(r['role']==role and r['local']==rows[0]['local'] for r in rows),
              role+' missing or mixed receivers')
        local=address(rows[0]['local'])
        check(local not in seen,'receiver reused')
        seen.add(local)
        check(ordered(rows,'rx'),role+' order, count or payload mismatch')
    if sfp is None:
        return dict(scope='stock ASM reception',source=src,wired=32,tdma=32,
                    generation=row['generation'],rings=rings,wdma=row['before']['ingress'],
                    ppe=row['before']['engine'],split_verified=False,
                    unicast_verified=False)
    return dict(scope='one ASM train',source=src,wdma=row['before']['sp'],
                ppe=row['before']['ppe'],direct_gdm=3 if row['before']['mask']==0x88000 else 2,
                sfp=32,lan=32,tdma=32,released=True,unicast_verified=False)


if __name__=='__main__':
    a=argparse.ArgumentParser()
    sub=a.add_subparsers(dest='cmd',required=True)
    p=sub.add_parser('router')
    p.add_argument('--stock',action='store_true',help='observe without arming the PPE split')
    p.add_argument('source',type=address)
    p=sub.add_parser('send')
    p.add_argument('--stock',action='store_true')
    p.add_argument('source',type=address)
    p.add_argument('report')
    p=sub.add_parser('receive')
    p.add_argument('role',choices=('sfp','lan','wired'))
    p.add_argument('local',type=address)
    p.add_argument('source',type=address)
    p=sub.add_parser('compare')
    p.add_argument('files',nargs=4,metavar='LOG')
    p=sub.add_parser('compare-stock')
    p.add_argument('files',nargs=3,metavar='LOG')
    args=a.parse_args()
    try:
        if args.cmd=='router':
            router(args.source,args.stock)
        elif args.cmd=='send':
            send(args.source,args.report,args.stock)
        elif args.cmd=='receive':
            receive(args.local,args.source,args.role)
        else:
            def read(path):
                with open(path,encoding='utf8') as f:
                    return [json.loads(line) for line in f]
            files=[read(x) for x in args.files]
            if args.cmd=='compare-stock':
                files.insert(1, None)
            emit(compare(*files))
    except (OSError,ValueError,KeyError,TypeError,IndexError,ImportError) as e:
        sys.exit(str(e))
