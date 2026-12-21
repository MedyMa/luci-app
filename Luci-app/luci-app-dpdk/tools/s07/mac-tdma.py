#!/usr/bin/env python3
"""S07. One 32-datagram upload. Temporary local sockets. No router config changes."""
import argparse,ipaddress,json,os,secrets,select,shlex,socket,subprocess,sys,time
from pathlib import Path
from sequence import packet,receipt,compare
ROOT=Path(__file__).resolve().parent
PORT=47988
# Sent over verified SSH on stdin, not installed. Filter by exact source
# and port before processing. Never export payload or endpoint identifiers.
RECEIVER=r'''
import socket,hashlib,time,json,struct
with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
    s.bind((gw,47988))
    s.connect((client,port))
    print("READY",flush=True)
    end=time.monotonic()+70
    records=[]
    warm=0
    while time.monotonic()<end:
        s.settimeout(max(.01,end-time.monotonic()))
        try: d=s.recv(2048)
        except socket.timeout: break
        if d==b"WARM"+bytes.fromhex(nonce):
            warm+=1
            if warm==3:print("WARM",flush=True)
            continue
        if warm>=3 and d==b"PREP"+bytes.fromhex(nonce):
            warm+=1
            if warm in (4,11,19,35,67):
                s.send(b"ACK"+bytes.fromhex(nonce))
            continue
        if warm<3 or len(d)<10 or d[:2]!=b'TD':continue
        tok,seq=struct.unpack_from('<II',d,2)
        if not records:end=min(end,time.monotonic()+2)
        records.append(dict(token=tok,seq=seq,size=len(d),side="rx",sha256=hashlib.sha256(d).hexdigest()))
        if len(records)>64:raise SystemExit(4)
    print(json.dumps(records),flush=True)
'''
# R4 initiates exactly one existing local CLI request. The only notification
# sent after a fresh round trip is the nonce and the armed token.
TRIGGER=r'''
import json,os,socket,subprocess
if request is not None:os.environ['S07_REQUEST_ID']=request
with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
    s.bind((router,0))
    s.settimeout(4)
    key=bytes.fromhex(nonce)
    s.sendto(key,(client,port))
    if s.recvfrom(128)!=(key+b'OK',(client,port)):
        raise SystemExit('Warmup failed')
    with subprocess.Popen(['/usr/libexec/rpcd/luci.dpdk','verify-tdma'],stdout=subprocess.PIPE) as p:
        for i,line in enumerate(p.stdout):
            obj=json.loads(line)
            if i==0 and obj.get("state")=="armed" and type(obj.get("token")) is int and 0<obj["token"]<2**32:
                s.sendto(bytes.fromhex(nonce)+obj["token"].to_bytes(4,"little"),(client,port))
            print(json.dumps(obj),flush=True)
        if p.wait():raise SystemExit(1)
'''
def private(x):
    a=ipaddress.IPv4Address(x)
    if a not in ipaddress.ip_network('10.0.0.0/8') and a not in ipaddress.ip_network('172.16.0.0/12') and a not in ipaddress.ip_network('192.168.0.0/16'):
        raise ValueError('仅允许局域网 IPv4')
    if a.packed[-1] in (0,255):raise ValueError('需要单播地址')
    return str(a)

def read_line(p,timeout):
    if not select.select([p.stdout],[],[],timeout)[0]:raise ValueError('等待 UCG 结果超时')
    line=p.stdout.readline(16384)
    if not line.endswith(b'\n'):raise ValueError('SSH 未完成或远端缺少 Python 3')
    return line.strip()

def ssh(host):
    return ['ssh','-T','-o','StrictHostKeyChecking=yes','-o','ClearAllForwardings=yes',
            '-o','UpdateHostKeys=no','-o','ForwardAgent=no','-o','ForwardX11=no',
            '-o','ConnectionAttempts=1','-o','ConnectTimeout=8','-o','NumberOfPasswordPrompts=1',
            host,'python3 -I -B -u -']

def prepare(client,router,gw,command,notify,request):
    if len(set((client,router,gw)))!=3:raise ValueError('需三个不同的局域网地址')
    nonce=secrets.token_hex(16)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as tx,socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as gate:
        tx.bind((client,0));tx.connect((gw,PORT))
        gate.bind((client,0))
        cfg='client=%r;router=%r;gw=%r;nonce=%r;'% (client,router,gw,nonce)
        code=cfg+'port=%d\n'%tx.getsockname()[1]+RECEIVER
        with subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=0) as remote:
            try:
                remote.stdin.write(code.encode());remote.stdin.close()
                if read_line(remote,45)!=b'READY':raise ValueError('接收端未就绪')
                for i in range(3):
                    tx.send(b'WARM'+bytes.fromhex(nonce))
                    time.sleep(.12)
                if read_line(remote,4)!=b'WARM':raise ValueError('保源预热未通过，停止。不要修改防火墙')
                notify(cfg+'port=%d;request=%r\n'%(gate.getsockname()[1],request)+TRIGGER)
                peer=None
                key=bytes.fromhex(nonce)
                end=time.monotonic()+55
                while True:
                    if time.monotonic()>=end:raise ValueError('未收到 R4 同轮通知')
                    gate.settimeout(max(.01,end-time.monotonic()))
                    message,source=gate.recvfrom(128)
                    if source[0]!=router:continue
                    if message==key and peer is None:
                        # Keep this socket and its 5-tuple for the train.
                        for _ in range(64):
                            tx.send(b'PREP'+key)
                            time.sleep(.005)
                        tx.settimeout(1.5)
                        if tx.recv(128)!=b'ACK'+key:raise ValueError('无同流回包')
                        peer=source
                        gate.sendto(key+b'OK',peer)
                        continue
                    if source!=peer or len(message)!=20 or message[:16]!=key:continue
                    token=int.from_bytes(message[16:],'little')
                    if token:break
                sent=[]
                for seq in range(32):
                    data=packet(token,seq)
                    if tx.send(data)!=len(data):raise ValueError('发送未完成')
                    sent.append(receipt(token,seq,data,'tx'))
                    time.sleep(.005)
                seen=json.loads(read_line(remote,6))
                if remote.wait(timeout=3)!=0 or not isinstance(seen,list) or len(seen)>64:
                    raise ValueError('接收记录不完整')
                return sent,seen
            finally:
                if remote.poll() is None:remote.kill()

def notify(code):
    print("预热通过。请在 40 秒内通过 DDNSTO 的 R4 终端运行下面一行。只在本机使用。",flush=True)
    print('python3 -IB -c '+shlex.quote('exec('+repr(code)+')'),flush=True)

def finish(sent,seen,raw,*,head=None,request=None,progress=None):
    if head is None:
        # Manual/legacy input can still verify endpoint order and integrity.
        head={'state':'armed','token':sent[0]['token']}
        request=None
    report=[head,json.loads(raw)]
    if not isinstance(report[1],dict):raise ValueError('缺少封存回执')
    result=compare(sent,seen,report,'up',request=request,progress=progress)
    result.update(sent=len(sent),received=len(seen),hardware_fork_verified=False,scope='one IPv4 UDP upload')
    if not seen:result.update(receiver_ordered=None,receiver_payloads_verified=None,receiver_duplicates=None)
    return result

def read_receipt(trigger,token):
    progress=None
    head=json.loads(read_line(trigger,6))
    raw=read_line(trigger,8)
    second=json.loads(raw)
    if isinstance(second,dict) and second.get('state')=='rx-progress':
        progress=second
        raw=read_line(trigger,4)
    if (not isinstance(head,dict) or head.get('state')!='armed' or
            head.get('token')!=token or trigger.wait(timeout=4) or
            trigger.stdout.read(1)):
        raise ValueError('R4 窗口未确认')
    return head,progress,raw

def replay(path):
    def unique(pairs):
        if len(dict(pairs))!=len(pairs):
            raise ValueError('重复字段')
        return dict(pairs)
    with open(path,encoding='utf8') as f:
        e=json.load(f,object_pairs_hook=unique)
    if not isinstance(e['ack'],dict) or not e['request']:
        raise ValueError('缺少独立窗口请求')
    return finish(e['sender'],e['receiver'],json.dumps(e['seal']),
                  head=e['ack'],request=e['request'],progress=e['progress'])


def main():
    if sys.argv[1:2]==['--replay']:
        if len(sys.argv)!=3:raise ValueError('需要一份 evidence.json')
        result=replay(sys.argv[2])
        print(json.dumps(result))
        if not result['train_matches']:raise SystemExit(2)
        return
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client',type=private,help='Mac 5 GHz IPv4')
    parser.add_argument('router',type=private,help='R4 LAN IPv4')
    parser.add_argument('gateway',type=private,help='UCG LAN IPv4')
    parser.add_argument('--r4-ssh',action='store_true',help='同时用已信任的 SSH 连接 R4，自动读取封存回执')
    parser.add_argument('--ssh-user',default='root')
    args=parser.parse_args()
    import re
    if not re.fullmatch('[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}',args.ssh_user):raise ValueError('无效用户')
    trigger=None
    head=progress=None
    request=secrets.token_hex(16) if args.r4_ssh else None
    def launch(code):
        nonlocal trigger
        trigger=subprocess.Popen(ssh('root@'+args.router),stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=0)
        trigger.stdin.write(code.encode())
        trigger.stdin.close()
    try:
        sent,seen=prepare(args.client,args.router,args.gateway,ssh(args.ssh_user+'@'+args.gateway),launch if args.r4_ssh else notify,request)
        print('已发送 32 个测试包。UCG 收到的候选数',len(seen))
        if trigger is not None:
            head,progress,raw=read_receipt(trigger,sent[0]['token'])
        else:
            raw=input('只粘贴 R4 输出的最后一行 JSON，不能使用 armed 行\n').strip()
        result=finish(sent,seen,raw,head=head,request=request,progress=progress)
    finally:
        if trigger is not None and trigger.poll() is None:
            trigger.kill()
            trigger.wait()
    out=Path('return');out.mkdir(mode=0o700,exist_ok=True)
    if out.is_symlink():raise ValueError('输出目录不可用')
    dest=out/('tdma-up-%d.json'%time.time_ns())
    # Keep independent inputs for offline replay, including negative results.
    evidence=dest.with_suffix('.evidence.json')
    with evidence.open('x') as f:
        json.dump(dict(sender=sent,receiver=seen,ack=head,progress=progress,
                       request=request,seal=json.loads(raw)),f,indent=2)
    with dest.open('x') as f:json.dump(result,f,indent=2)
    print(dest,json.dumps(result))
if __name__=='__main__':
    os.umask(0o077)
    try:main()
    except (ValueError,TypeError,KeyError,AttributeError,OSError,EOFError,subprocess.SubprocessError) as err:
        sys.exit('核验未完成。'+(str(err) if type(err) is ValueError else '请核对 SSH、保源、UDP 可达性、JSON 与时限。'))
