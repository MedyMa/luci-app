#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Offline passive sampler, configuration and copied-ring regressions."""
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

root = Path(__file__).resolve().parents[1]
rpc = runpy.run_path(str(root / 'root/usr/libexec/rpcd/luci.dpdk'))
env = rpc['sample'].__globals__
app = root.parent / 'dpdk/app'
zero = dict(frames=0, bytes=0, ipv4=0, ipv6=0, tagged=0, arp=0, duration_ms=2000, limited=False)
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    pref = path / 'pref'
    cache = path / 'sample'
    env.update(PREFERENCE=str(pref), SAMPLE=str(cache), LOCK=str(path / 'lock'),
               time=SimpleNamespace(monotonic=lambda: 10, sleep=lambda _: None),
               run=Mock(), service=lambda: ('monitor', 11), pair_active=lambda: False,
               get_source=lambda _: dict(sample=True, name='lan0', index=3),
               ppe_snapshot=lambda: None)
    record = dict(source='lan', pid=11, index=3, name='lan0', stats=zero, time=9999)
    for bad in (None, dict(time=2000), dict(time=10001), dict(index=4), dict(pid=True),
                dict(stats={}), dict(stats=dict(zero, bytes=1)), dict(stats=dict(zero, socket_drops=1)),
                dict(stats=dict(zero, duration_ms=0)), dict(stats=dict(zero, frames=True)),
                dict(stats=dict(zero, truncated=1)), dict(stats=dict(zero, classifier='active'))):
        cache.write_text(json.dumps(dict(record, **bad) if bad else []))
        assert rpc['snapshot']() == {'monitoring': True}, bad
    cache.write_text(json.dumps(record))
    sample = rpc['snapshot']()['stats']
    assert sample == zero and 'npu_frames' not in sample
    assert rpc['sample_deadline'](94999, 6) and not rpc['sample_deadline'](95000, 6)
    assert not rpc['sample_deadline'](0, 5) and not rpc['sample_deadline'](None, 8)
    print('PASS missing, stale, identity, classifier, true zero and load boundaries')
    for value in ('dpdkmirror0\n','wan\nlan','lan0','lan','LAN\n'):
        pref.write_text(value)
        assert rpc['saved_source']() is None
    rpc['remember']('wan')
    assert pref.read_bytes() == b'wan\n'
    env['run'].reset_mock()
    with patch.object(env['os'].path, 'islink', return_value=False):
        rpc['remember']('wan')
    env['run'].assert_called_once_with(env['INIT'], 'enable')
    env['run'].reset_mock()
    with patch.object(env['os'].path, 'islink', return_value=True):
        rpc['remember']('wan')
    env['run'].assert_not_called()
    env['status'] = lambda: dict(mode='normal', engine=True, conflicts=[])
    rpc['restore']()
    env['run'].assert_called_with(env['INIT'], 'start', 'monitor', 'wan')
    try:
        rpc['call']('stop', {})
        raise AssertionError('unconfirmed stop')
    except ValueError:
        assert pref.exists()
    env['service'] = lambda: ('normal', None)
    rpc['call']('stop', {})
    assert pref.read_bytes() == b'off\n' and rpc['saved_source']() is None
    env['run'].reset_mock()
    rpc['restore']()
    env['run'].assert_not_called()
    assert rpc['snapshot']() == {'monitoring': False}
    print('PASS remembered role, boot restore, failed stop retains, confirmed stop clears')

    # Only a busy flock is retryable. Stop/role changes during the
    # wait must win and a permanent owner must not hold up the worker.
    for change in ('release', 'off', 'wan', 'timeout'):
        now = [0]
        rpc['remember']('lan')
        def retry(delay):
            now[0] += delay
            if change in ('off', 'wan'):
                rpc['remember'](change)
        launch = Mock()
        with patch.dict(env, call=launch, time=SimpleNamespace(monotonic=lambda: now[0], sleep=retry)):
            owner = BlockingIOError if change == 'timeout' else [BlockingIOError(), None]
            with patch.object(env['fcntl'], 'flock', side_effect=owner):
                rpc['restore']()
        if change == 'release':
            launch.assert_called_once_with('monitor', {'source': 'lan'})
        else:
            launch.assert_not_called()
        assert now[0] == (rpc['RESTORE_WAIT'] if change == 'timeout' else .5)
    print('PASS restore lock contention, concurrent stop, role change, bounded timeout')

    # Cancel an in-flight boot attempt and time out a missing netifd role.
    rpc['remember']('lan')
    now=[0]
    def wait(seconds):
        now[0]+=seconds
    env.update(time=SimpleNamespace(monotonic=lambda:now[0], sleep=wait),
               get_source=Mock(side_effect=OSError),run=Mock())
    rpc['restore']()
    assert now[0]==rpc['RESTORE_WAIT'] and rpc['saved_source']()=='lan'
    env['run'].assert_not_called()
    def cancel(key):
        rpc['call']('stop',{})
        return dict(name='new0',index=9,sample=True)
    env['get_source']=cancel
    rpc['restore']()
    env['run'].assert_not_called()
    assert pref.read_bytes() == b'off\n'
    pref.unlink()
    pref.symlink_to(cache)
    assert rpc['saved_source']() is None
    pref.unlink()
    print('PASS missing role timeout, stop during boot and symlink rejection')

    # Failed pair acquisition must request teardown, never persist lab mode.
    ports={k:dict(ready=True,index=i+2) for i,k in enumerate(rpc['LAB'])}
    state=dict(mode='normal',saved_source=None,engine=True,uio=True,isolated=True,
               hnat=False,conflicts=[],ports=ports)
    env.update(status=lambda:state, ports=lambda _:ports,run=Mock())
    for changed in (True,False):
        env['run'].reset_mock()
        env['ports']=lambda _:dict(ports,dpdklab0=dict(ready=True,index=99)) if changed else ports
        try:
            rpc['call']('start',{})
            raise AssertionError('unexpected pair acquisition')
        except ValueError:
            pass
        expected=[] if changed else [(env['INIT'],'start','isolated'),(env['INIT'],'stop')]
        assert [c.args for c in env['run'].call_args_list]==expected
        assert not pref.exists()
    print('PASS replacement port rejected and failed lab acquisition unwound')

    # Compile the production receive loop with deterministic synthetic packets.
    main = (app / 'main.c').read_text()
    queues = main[main.index('static int queues_ready'):main.index('static int forward')]
    (path / 'rte_cycles.h').touch()
    (path / 'rte_ethdev.h').write_text(r'''
#include <stdint.h>
#include <stdlib.h>
#include "dpdk_uio.h"
#define RTE_MIN(a,b) ((a)<(b)?(a):(b))
struct rte_mbuf { unsigned len; unsigned char frame[64]; };
struct rte_eth_stats { uint64_t imissed, ierrors, ipackets, ibytes, rx_nombuf; };
static int scenario, read_once;
static uint64_t rte_get_timer_hz(void) { return 100; }
static uint64_t rte_get_timer_cycles(void) { return read_once ? 200 : 0; }
static unsigned rte_eth_rx_burst(unsigned port, unsigned q, struct rte_mbuf **pkts, unsigned n) {
    static struct rte_mbuf m = { .len=64, .frame={[12]=8} };
    read_once=1;
    *pkts=&m;
    return scenario==1;
}
#define rte_pktmbuf_pkt_len(m) ((m)->len)
#define rte_pktmbuf_read(m,o,c,s) ((m)->frame)
#define rte_pktmbuf_free(m) ((void)0)
#define if_nametoindex(n) 7
static int rte_eth_stats_get(unsigned port, struct rte_eth_stats *s) {
    s->ipackets=scenario==1 || scenario==4;
    s->ibytes=scenario==1 ? 64 : 0;
    s->rx_nombuf=scenario==2;
    s->imissed=scenario==3;
    s->ierrors=scenario==6;
    return scenario==5 ? -1 : 0;
}
''')
    code = '#include "sample.c"\n#include <assert.h>\n' + queues + r'''
void flow_init(void) {}
int cx0_allowed(void) { return 0; }
void flow_packet(int *f,const unsigned char *p,unsigned c,unsigned w) {}
void flow_flush(int *f) {}
void flow_report(void) {}
int main(int argc, char **argv) {
    struct dpdk_map m = {.online=1};
    m.rx.tail=UINT32_MAX; m.rx.head=SLOTS-1;
    assert(queues_ready(&m));
    m.rx.head++;
    assert(!queues_ready(&m));
    m.rx.head=0; m.tx.tail=1;
    assert(!queues_ready(&m));
    m.tx.head=2; m.online=0;
    assert(!queues_ready(&m));
    scenario=atoi(argv[1]);
    volatile sig_atomic_t stop=0;
    return monitor("fixture",7,0,&stop);
}
'''
    exe = path / 'monitor'
    subprocess.run(['cc','-fsanitize=undefined,bounds','-fno-sanitize-recover=all',
                    '-I',path,'-I',app,'-x','c','-','-o',exe],input=code,text=True,check=True)
    for i in range(7):
        result = subprocess.run([exe,str(i)],capture_output=True)
        if i < 2:
            assert not result.returncode
            row = json.loads(result.stdout)
            rpc['validate_sample'](row)
            assert row['frames'] == row['ipv4'] == i and row['bytes'] == 64*i
        else:
            assert result.returncode == 1 and not result.stdout, i
    print('PASS copied ring wrap, overrun, offline, passive IPv4, empty, no mbuf, drops and invalid stats')
