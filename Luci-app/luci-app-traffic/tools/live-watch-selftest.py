#!/usr/bin/env python3
"""Run the four Traffic watch paths with BusyBox, jshn and fake clocks."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

root=Path(__file__).resolve().parents[1]/'root/usr'
src=root/'share/traffic'
with tempfile.TemporaryDirectory() as work:
    d=Path(work)
    # Mirror the installed layout without writing any binaries to the checkout.
    installed=d/'share'
    installed.mkdir()
    for p in src.iterdir():
        if p.name != 'npu-cache':
            (installed/p.name).symlink_to(p)
    subprocess.run(['cc','-O2',src.parents[3]/'src/npu-cache.c','-ljson-c',
                    '-o',installed/'npu-cache'],check=True)
    src=installed
    env=dict(os.environ,STATE_DIR=work,SELF_DIR=str(src),TRAFFIC_PROC_UPTIME=str(d/'up'),
             TRAFFIC_BOOT_ID=str(d/'id'),TRAFFIC_PROC_NET_DEV=str(d/'absent'),
             PATH=work+':'+os.environ['PATH'],WALL='1700000000')
    def script(name,body):
        (d/name).write_text('#!/bin/sh\n'+body+'\n')
        (d/name).chmod(0o755)
    def call(name,*args):
        return subprocess.run(['busybox','ash',str(d/name),*args],env=env,
            text=True,input='{}\n',capture_output=True,check=True,timeout=4).stdout
    def clock(t):
        (d/'up').write_text(f'{t} 0.0\n')
    def poll():
        return json.loads(call('rpc','call','getLive'))
    def verify(ok,case):
        for name in ('live.json','npu.json'):
            (d/name).unlink(missing_ok=True)
        call('live')
        assert (d/'live.json').exists()==ok,(case,'live')
        call('collect')
        assert (d/'npu.json').exists()==ok,(case,'npu')
        assert call('rt').strip()==('1' if ok else '2'),(case,'realtime')
        print('PASS',case)
    script('date','echo "$WALL"')
    script('status',"""echo '{"schema":3,"npu":{},"tunnels":{},"accounting":{}}'""")
    script('rpc',(root/'libexec/rpcd/luci.traffic').read_text().replace(
        '/usr/share/libubox/jshn.sh',env['JSHN_SH']).replace('/usr/bin/mtk-tops-status',str(d/'status')))
    script('live',(src/'live.sh').read_text())
    script('rt','sleep() { echo "$1"; exit 0; }\n'+(src/'realtime.sh').read_text())
    c=(src/'collector.sh').read_text()
    script('collect',c[c.index('collect_npu()'):c.index('\n}',c.index('collect_npu()'))+2]
           .replace('/usr/bin/mtk-tops-status',str(d/'status'))+'\ncollect_npu')
    boot='01234567-1234-1234-1234-123456789abc'
    (d/'id').write_text(boot+'\n')
    (d/'live.env').write_text('WAN_IF=\nSOURCE=nft\n')
    watch=d/'live.watch'
    clock('0.00')
    verify(False,'cold without reader')
    assert poll()['ready']==0 and watch.read_text()==f'v2 {boot} 0\n'
    verify(True,'first poll at boot')
    for marker in ['1700000000','0','v1 1','v3 '+boot+' 0','v2 '+boot+' 01','v2 '+boot+' 0 junk']:
        watch.write_text(marker+'\n')
        verify(False,'legacy or malformed '+marker)
    clock('4500000.25')
    poll()
    assert watch.read_text()==f'v2 {boot} 4500000250\n'
    env['WALL']='100'
    clock('4500001.25')
    verify(True,'wall rollback')
    assert poll()['age_ms']==0
    assert json.loads(call('rpc','call','getNpuStatus'))['age_ms']==0
    clock('4500002.00')
    env['WALL']='2100000000'
    assert json.loads(call('rpc','call','getNpuStatus'))['age_ms']==750
    env['WALL']='2100000000'
    # A slow provider must not make a 12-second-old sample look new.
    original=(d/'status').read_text()
    script('status', 'echo "4500014.00 0" > "$TRAFFIC_PROC_UPTIME"\n'+original)
    call('collect')
    slow=json.loads(call('rpc','call','getNpuStatus'))
    assert slow['age_ms']==12000,slow
    print('PASS provider duration included',slow['age_ms'])
    (d/'status').write_text(original)
    # Reopen after inactivity without starting a background watch.
    from concurrent.futures import ThreadPoolExecutor
    watch.unlink()
    clock('4500100.00')
    script('status', 'echo read >> "$STATE_DIR/reads"\nsleep .1\n'+original)
    def reopen(_):
        return json.loads(call('rpc','call','getNpuStatus'))
    with ThreadPoolExecutor(4) as pool:
        results=list(pool.map(reopen,range(4)))
    assert all(r['age_ms']==0 for r in results),results
    assert (d/'reads').read_text()=='read\n' and not watch.exists()
    clock('4500150.00')
    script('status', 'echo "{}"')
    assert reopen(0)['age_ms']==50000
    (d/'status').write_text(original)
    clock('4500151.00')
    assert reopen(0)['age_ms']==0
    (d/'npu.json').unlink()
    assert reopen(0)['age_ms']==0
    print('PASS cold, stale, concurrent, malformed and recovered reads')
    watch.write_text(f'v2 {boot} 4500001250\n')
    clock('4500061.25')
    verify(True,'wall forward exactly 60s')
    clock('4500061.26')
    verify(False,'expired 60.01s')
    clock('4500000.00')
    verify(False,'future marker')
    poll()
    verify(True,'new reader replaces expired or future marker')
    (d/'id').write_text('a'+boot[1:]+'\n')
    verify(False,'different boot')
    clock('bad')
    assert poll()['ready']==0
    verify(False,'missing valid uptime')

    # Optional real r47 checkout. Exercise all writer / WAN / NPU versions.
    if os.environ.get('TRAFFIC_R47'):
        old=Path(os.environ['TRAFFIC_R47'])/'root/usr'
        script('oldrpc',(old/'libexec/rpcd/luci.traffic').read_text().replace(
            '/usr/share/libubox/jshn.sh',env['JSHN_SH']))
        script('oldlive',(old/'share/traffic/live.sh').read_text())
        script('oldrt','sleep() { echo "$1"; exit 0; }\n'+(old/'share/traffic/realtime.sh').read_text())
        c=(old/'share/traffic/collector.sh').read_text()
        script('oldcollect',c[c.index('collect_npu()'):c.index('\n}',c.index('collect_npu()'))+2]
               .replace('/usr/bin/mtk-tops-status',str(d/'status'))+'\ncollect_npu')
        clock('1.00')
        for writer in ('old',''):
            call(writer+'rpc','call','getLive')
            for wan in ('old',''):
                for npu in ('old',''):
                    (d/'live.json').unlink(missing_ok=True)
                    (d/'npu.json').unlink(missing_ok=True)
                    call(wan+'live')
                    call(npu+'collect')
                    assert (d/'live.json').exists()==(wan==writer)
                    assert (d/'npu.json').exists()==(npu==writer)
                    for rt in ('old',''):
                        assert call(rt+'rt').strip()==('1' if rt==writer else '2')
                    print('PASS mixed rpc/live/collector',writer or 'new',wan or 'new',npu or 'new')
        # Demonstrate the baseline defect on the same fake clock.
        for wall in ('2099999900','2100000100'):
            env['WALL']='2100000000'
            call('oldrpc','call','getLive')
            env['WALL']=wall
            for file in ('live.json','npu.json'):
                (d/file).unlink(missing_ok=True)
            call('oldlive')
            call('oldcollect')
            assert not (d/'live.json').exists() and not (d/'npu.json').exists()
            assert call('oldrt').strip()=='2'
            print('REPRO r47 wall jump pauses all three consumers',wall)
