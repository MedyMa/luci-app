#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Standard BPI-R4 only. Run only on an isolated test bridge. No flash or service change."""
import argparse
import errno
import fcntl
import hashlib
import stat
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
    # Older providers default to a mean/Core0 guard. Check every RX core
    # at session entry and on both sides of the one observation request.
    check(callable(rpc.get('load_sample')), 'missing per-core load provider')
    _,peak=rpc['load_sample'](all_cores=True)
    check(type(peak) is int and 0 <= peak < 95000,'NPU peak unknown or high')
    mode,pid = rpc['service']()
    r = rpc['current_sample'](pid) if mode == 'monitor' else None
    check(r and r['source'] in ('lan','wan') and 0 <= r['age_ms'] < 5000,
          'need fresh LAN/WAN monitor window')
    stats = r['stats']
    cur = stats.get('ps_session')
    load = stats.get('npu_milli')
    rx = stats.get('tdma_rx') or {}
    check(stats.get('reduced') is False and cur and (session is None or session == cur) and
          type(load) is int and 0 <= load < 95000 and rx.get('generation') and
          rx.get('stride',1) == 1 and stats.get('rx_observer') in ('idle','sampled')
          and not rpc['pair_active']() and not rpc['dma_reserved'](),
          'session, load, port ownership or TDMA observer unavailable')
    return cur


def plan(row, src):
    check(all(type(row.get(k)) is int for k in ('backend','armed','split','restore','owned',
          'bound','source','mask','sp','ppe','slot','error','fault','epoch')) and
          all(row[k] == 1 for k in ('backend','armed','split','restore','owned','bound')) and
          row['source'] == int(ipaddress.IPv4Address(src)) and
          row['mask'] in (0x88000,0xc0000) and row['sp'] in (8,9,13) and
          0 <= row['ppe'] <= 2 and 0 <= row['slot'] < 2**32 and not row['error'] and
          not row['fault'] and 0 < row['epoch'] < 2**32, 'no stable dual destination FOE')


def selector(src):
    return int.from_bytes(ipaddress.IPv4Address(src).packed, 'little')


def ordinary(state):
    check(all(type(state.get(k)) is int for k in
              ('backend','armed','owned','fault','split','restore','bound','error'))
          and not state['error'], 'unknown or failed backend')
    check(state['backend']==1 and not any(state[k] for k in
          ('armed','owned','fault','split','restore','bound')), 'split not idle')


def stock_binding(state,src):
    ordinary(state)
    check(all(type(state.get(k)) is int for k in ('stock','ingress','target','sender',
          'members','engine','index','binding','mdb','epoch')) and
          state['stock']==state['members']==1 and state['ingress'] in (8,9,13) and
          state['sender']==int(ipaddress.IPv4Address(src)) and state['target']==10 and
          0 <= state['engine'] <= 2 and 0 <= state['index'] < 2**32 and
          0 < state['binding'] < 2**64 and 0 <= state['mdb'] < 2**32 and
          0 <= state['epoch'] < 2**32,
          'no single-listener WDMA to TDMA binding for this source')


def unique(pairs):
    check(len(dict(pairs)) == len(pairs), 'duplicate JSON key')
    return dict(pairs)


def nonce(value):
    check(type(value) is str and len(value) == 32 and value != '0'*32 and
          all(c in '0123456789abcdef' for c in value), 'invalid session ID')
    return value


def request_for(src, passive, listeners, salt):
    # Bind each independent listener after it joined, before the arm.
    roles = ['wired'] if passive else ['sfp', 'lan']
    check(len(listeners) == len(roles), 'incorrect listener count')
    labels, addresses = set(), {address(src)}
    for role, item in zip(roles, listeners):
        tag, local, label = item.split('@')
        check(tag == role and address(local) not in addresses and nonce(label) not in labels,
              'wrong role or shared listener')
        addresses.add(local)
        labels.add(label)
    key = '|'.join(['s07-asm-v2', src, nonce(salt)] + listeners)
    return nonce(hashlib.sha256(key.encode('ascii')).hexdigest()[:32])


def arm_group(rpc, session, old, src):
    """MDB notifications and NPU group programming can lag both listener joins."""
    ordinary(old)
    epoch = old['epoch']
    deadline = time.monotonic() + 3
    for attempt in range(8):
        if attempt:
            time.sleep(.15)
            healthy(rpc, session)
            check(rpc['probe_gate'](rpc['current_sample'](rpc['service']()[1]),
                                    rpc['ppe_snapshot']()) == 'ready', 'PPE no longer ready')
            job = rpc['probe_read'](session)
            check(not job or job['state'] not in ('running', 'queued'), 'diagnostic busy')
            current = get_state()
            ordinary(current)
            check(current['epoch'] == epoch, 'split changed while waiting for listeners')
            check(time.monotonic() < deadline, 'multicast learning timeout')
        try:
            set_state(src)
            return
        except OSError as exc:
            # Only these two pre-arm errors leave the kernel serial untouched.
            # Never cancel a session unless our own write succeeded.
            if exc.errno not in (errno.ENOENT, errno.EBUSY):
                raise
            if attempt == 7 or time.monotonic() >= deadline:
                raise ValueError('multicast group not ready: check snooping and two independent '
                                 'wired listeners joined to ' + GROUP) from exc


def router(src, passive, listeners, *, on_seal=None):
    check(os.geteuid()==0, 'root required')
    rpc=runpy.run_path(RPC)['train_request'].__globals__
    if 'read_train_rings' not in rpc or 'asm_source' not in rpc['train_request'].__code__.co_varnames:
        raise ValueError('requires DPDK r55 and NPU r52')
    salt = os.urandom(16).hex()
    os.environ['S07_REQUEST_ID'] = request_for(src, passive, listeners, salt)
    with open('/var/lock/wdma-tdma-mcast.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        session=healthy(rpc)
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
            if on_seal is not None:
                result['cooperation']=on_seal(result)
            healthy(rpc,session)
            end=get_state()
            stock_binding(end,src)
            check(before==end,'stock binding changed during measurement')
            emit(dict(result,mode='stock',before=before,after=end,listener_salt=salt))
            return
        arm_group(rpc, session, old, src)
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
            if on_seal is not None:
                result['cooperation']=on_seal(result)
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
        if on_seal is not None:
            # Keep the final hardware-provider readback alongside the
            # cooperative receipt. Never credit a different session.
            ordinary(final)
            check(final['epoch'] == state['epoch'], 'cleanup session changed')
            result['cleanup'] = {k:final[k] for k in
                ('backend','armed','owned','split','restore','bound','error','fault','epoch')}
        emit(dict(result, before=state, after=end, released=True, listener_salt=salt))


def arm_ids(ack):
    return {k:nonce(ack.get(k)) for k in ('request_id','arm_id')}


def live_arm(path):
    # Independent management path, atomically delivered while listening.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(fd)
        check(stat.S_ISREG(st.st_mode) and 0 < st.st_size <= 1024, 'invalid live arm file')
        raw = stream.read(1025)
    check(len(raw) == st.st_size, 'arm file changed')
    ack = json.loads(raw, object_pairs_hook=unique)
    check(type(ack) is dict and ack.get('state') == 'armed' and
          type(ack.get('token')) is int and 0 < ack['token'] < 2**32, 'invalid live arm')
    return dict(token=ack['token'], **arm_ids(ack))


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
            return json.loads(raw,object_pairs_hook=unique)
        ready=dict(state='warmup',source=src)
        if passive:
            ready['mode']='stock'
        check(line(time.monotonic()+15)==ready, 'wrong source or no arm')
        ack=line(time.monotonic()+14,True)
        check(ack['state']=='armed' and type(ack['token']) is int and 0<ack['token']<2**32,
              'invalid arm')
        ids=arm_ids(ack)
        print(json.dumps(ack),file=report,flush=True)
        for seq in range(32):
            data=train.packet(ack['token'],seq)
            check(sock.send(data)==len(data),'UDP send failed')
            emit(dict(train.receipt(ack['token'],seq,data,'tx'),source=src,**ids))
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


def receive(local,src,role,arm_path):
    check(not os.path.lexists(arm_path), 'use a fresh arm file')
    import sequence as train
    import socket
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind((GROUP,DPORT))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(GROUP)+socket.inet_aton(local))
        listener=nonce(os.urandom(16).hex())
        print('@'.join((role,local,listener)), file=sys.stderr, flush=True)
        start=time.monotonic_ns()
        count=0
        last=start
        arm=None
        end=start+50_000_000_000
        while time.monotonic_ns()<end:
            if arm is None:
                arm=live_arm(arm_path)
                if arm:
                    armed=time.monotonic_ns()
                    check(start<=armed<end,'late control record')
            sock.settimeout(max(.001,min(.2,(end-time.monotonic_ns())/1e9)))
            try:
                data,peer=sock.recvfrom(2048)
            except socket.timeout:
                continue
            if peer!=(src,SPORT) or data==b'WARM'+bytes(60):
                continue
            item=train.decode(data)
            check(item,'malformed datagram on controlled flow')
            last=time.monotonic_ns()
            count+=1
            check(count<=32, 'extra controlled datagram')
            emit(dict(train.receipt(*item,data,'rx'), source=src, local=local, role=role,
                      listener=listener, at_ms=(last-start)//1000000))

        # An ordered prefix is insufficient if the listener died before
        # a late duplicate could be observed.
        finish=time.monotonic_ns()
        check(arm and live_arm(arm_path)==arm, 'missing or changed live arm')
        emit(dict(state='closed',source=src,local=local,role=role,count=count,**arm,
                  listener=listener,arm_ms=(armed-start)//1000000,
                  elapsed_ms=(finish-start)//1000000,quiet_ms=(finish-last)//1000000))


def compare(sent,sfp,lan,report):
    import sequence as train
    check(len(report)==3 and len(sent)==32,'missing sender or router record')
    src=address(sent[0]['source'])
    ack,progress,row=report
    # The UDP token alone can be reused. Bind the observations from the
    # sender's live control stream to the seal without changing wire bytes.
    ids=arm_ids(sent[0])
    check(all(arm_ids(r)==ids for r in sent) and arm_ids(ack)==ids,
          'sender and router have different windows')
    check(type(row.get('asm_source')) is int and ack.get('state')=='armed' and progress.get('state')=='rx-progress' and
          row.get('state')=='seen' and row.get('asm_source')==selector(src) and
          train.window_status(ack,progress,row,ids['request_id'])=='matched',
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
    check(train.ring_status(row)=='correlated', 'missing, expired or inconsistent ASM ring receipt')
    def ordered(rows,side):
        return len(rows)==32 and all(all(type(r.get(k)) is int for k in ('seq','size','token')) and
            {k:r.get(k) for k in ('token','seq','side','size','sha256')}==
            train.receipt(token,i,train.packet(token,i),side) for i,r in enumerate(rows))
    check(ordered(sent,'tx'),'incorrect sender sequence')
    rings=window.get('rings')
    check(rings['marked'] and rings['copies']==rings['marked'], 'inconsistent ASM receipt masks')
    if sfp is None:
        check(row.get('mode')=='stock' and 'released' not in row, 'split result in stock test')
        stock_binding(row['before'],src)
        stock_binding(row['after'],src)
        check(row['before']==row['after'], 'stock binding changed')
        targets=[('wired',lan)]
    else:
        plan(row['before'],src)
        check('mode' not in row and row['before']==row['after'] and row['released'] is True,
              'flow changed or not released')
        targets=[('sfp',sfp),('lan',lan)]
    seen={src}
    listeners=[]
    for role,rows in targets:
        check(all(r['source']==src for r in sent+rows),'sender changed')
        check(rows and all(r['role']==role and r['local']==rows[0]['local'] for r in rows),
              role+' missing or mixed receivers')
        local=address(rows[0]['local'])
        check(local not in seen,'receiver reused')
        seen.add(local)
        close=rows[-1]
        check(close.get('state')=='closed' and type(close.get('count')) is int and
              close['count']==32 and type(close.get('elapsed_ms')) is int and
              close['elapsed_ms']>=50000 and type(close.get('quiet_ms')) is int and
              500<=close['quiet_ms']<=close['elapsed_ms'], 'missing full listener interval')
        label=nonce(close.get('listener'))
        check(arm_ids(close)==ids and type(close.get('token')) is int and close['token']==token and
              type(close.get('arm_ms')) is int and 0<=close['arm_ms']<50000 and
              all(r.get('listener')==label for r in rows), 'wrong receiver window')
        listeners.append('@'.join((role,local,label)))
        times=[r.get('at_ms') for r in rows[:-1]]
        check(times and all(type(x) is int and 0<=x<50000 for x in times) and
              times==sorted(times) and 0<=close['elapsed_ms']-times[-1]-close['quiet_ms']<=1,
              'invalid listener timeline')
        check(ordered(rows[:-1],'rx'),role+' order, count or payload mismatch')
    check(request_for(src,sfp is None,listeners,row.get('listener_salt'))==ids['request_id'],
          'window does not bind these listeners')
    if sfp is None:
        return dict(scope='stock ASM reception',source=src,wired=32,tdma=32,
                    generation=row['generation'],rings=rings,wdma=row['before']['ingress'],
                    ppe=row['before']['engine'],split_verified=False,
                    token=token,binding=row['before']['binding'],**ids,
                    receiver=local,ordered=True,hardware_fork_verified=False,
                    unicast_verified=False)
    return dict(scope='one ASM train',source=src,wdma=row['before']['sp'],
                ppe=row['before']['ppe'],direct_gdm=3 if row['before']['mask']==0x88000 else 2,
                sfp=32,lan=32,tdma=32,ordered=True,released=True,token=token,generation=row['generation'],
                hardware_fork_verified=False,unicast_verified=False,**ids)


if __name__=='__main__':
    a=argparse.ArgumentParser()
    sub=a.add_subparsers(dest='cmd',required=True)
    p=sub.add_parser('router')
    p.add_argument('--stock',action='store_true',help='observe without arming the PPE split')
    p.add_argument('source',type=address)
    p.add_argument('--listeners',nargs='+',required=True)
    p=sub.add_parser('send')
    p.add_argument('--stock',action='store_true')
    p.add_argument('source',type=address)
    p.add_argument('report')
    p=sub.add_parser('receive')
    p.add_argument('role',choices=('sfp','lan','wired'))
    p.add_argument('local',type=address)
    p.add_argument('source',type=address)
    p.add_argument('--arm-file',required=True)
    p=sub.add_parser('compare')
    p.add_argument('files',nargs=4,metavar='LOG')
    p=sub.add_parser('compare-stock')
    p.add_argument('files',nargs=3,metavar='LOG')
    args=a.parse_args()
    try:
        if args.cmd=='router':
            router(args.source,args.stock,args.listeners)
        elif args.cmd=='send':
            send(args.source,args.report,args.stock)
        elif args.cmd=='receive':
            receive(args.local,args.source,args.role,args.arm_file)
        else:
            def read(path):
                with open(path,encoding='utf8') as f:
                    return [json.loads(line,object_pairs_hook=unique) for line in f]
            files=[read(x) for x in args.files]
            if args.cmd=='compare-stock':
                files.insert(1, None)
            emit(compare(*files))
    except (OSError,ValueError,KeyError,TypeError,IndexError,ImportError) as e:
        sys.exit(str(e))
