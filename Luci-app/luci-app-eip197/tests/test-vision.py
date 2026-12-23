# SPDX-License-Identifier: GPL-2.0-only
"""Exercise the policy, ACL, old settings, boot and counter decoding in isolation."""
import json
import runpy
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

root = Path(__file__).resolve().parents[1] / 'root'
rpc = SimpleNamespace(**runpy.run_path(str(root / 'usr/libexec/rpcd/luci.eip197')))
env = rpc.vision.__globals__
acl = json.loads((root / 'usr/share/rpcd/acl.d/luci-app-eip197.json').read_text())['luci-app-eip197']
assert 'vision' in acl['write']['ubus']['luci.eip197'] and 'vision' not in acl['read']['ubus']['luci.eip197']
assert rpc.METHODS['vision'] == {'mode': ''}
db = {'mode': 'auto', 'tx_mode': 'native'}
pending = {}
driver = dict(epoch='a'*32, loaded=True, mode='auto', state='ready',
              tls_rx_registered='1', tls_registered='1', tx_mode='native')
core = dict(ok=True, vision=1, total=1)
fail = False


def uci(op, name):
    if op == 'changes':
        return 'pending' if pending else ''
    key = name.split('.')[-1]
    if op == 'get':
        if key not in db:
            raise subprocess.CalledProcessError(1, 'uci')
        return db[key]
    if op == 'set':
        k, v = key.split('=')
        pending[k] = v
    elif op == 'commit':
        if fail:
            raise OSError('commit failure')
        db.update(pending)
        pending.clear()
    elif op == 'revert':
        pending.clear()
    else:
        raise AssertionError(op)


with tempfile.TemporaryDirectory() as tmp:
    policy, stats = Path(tmp)/'policy', Path(tmp)/'stats'
    env.update(XR_POLICY=tmp+'/xr', MI_POLICY=tmp+'/mi', MI_STATS=tmp+'/stats-mi', LOCK=tmp+'/lock', VISION_POLICY=str(policy), VISION_STATS=str(stats),
               GUARD=tmp+'/guard', POLICY=tmp+'/trojan', uci=uci, status=lambda **kw: driver.copy(),
               check_core=lambda: core, set_mode=lambda mode: driver.update(mode=mode))
    assert rpc.vision_preference() == rpc.vision_mode() == 'off'
    assert rpc.run_locked('vision', {'mode': 'rx', 'extra': 1}) == 'invalid'
    assert rpc.vision('bad') == 'invalid'
    for key, value in [('epoch', None), ('mode', 'cpu'), ('state', 'failed'), ('tls_rx_registered', '0')]:
        old = driver[key]
        driver[key] = value
        assert rpc.vision('rx') == 'health'
        driver[key] = old
    core['total'] = 2
    assert rpc.vision('both') == 'core' and not policy.exists()
    core['total'] = 1
    driver['tls_registered'] = '0'
    assert rpc.vision('both') == 'health'
    assert rpc.run_locked('vision', {'mode': 'rx'}) == ''
    assert policy.read_bytes() == b'rx\n' and db['vision'] == 'rx'
    driver['tls_registered'] = '1'
    fail = True
    try:
        rpc.vision('both')
    except OSError:
        pass
    else:
        raise AssertionError('commit should fail')
    assert rpc.vision_mode() == db['vision'] == 'rx' and not pending
    fail = False
    assert not rpc.vision('both')
    assert not rpc.run_locked('apply', {'mode': 'cpu', 'load': False})
    assert rpc.vision_mode() == 'off' and db['vision'] == 'both'
    assert not rpc.restore() and rpc.vision_mode() == 'off'
    db['mode'] = 'auto'
    assert not rpc.restore() and rpc.vision_mode() == 'both'
    core['ok'] = False
    assert not rpc.vision('off') and db['vision'] == 'off'
    assert rpc.vision_stats() == {}
    for n in (63, 65):
        stats.write_bytes(bytes(n))
        assert rpc.vision_stats() == {}
    values = [0, 1, 2, 3, 2**64-1, 2**53+1, 6, 7]
    stats.write_bytes(b''.join(i.to_bytes(8, 'little') for i in values))
    assert list(rpc.vision_stats().values()) == list(map(str, values))
print('PASS Vision ACL, legacy defaults, health gates, mixed cores, rollback, boot, u64')

assert 'mihomo' in acl['write']['ubus']['luci.eip197'] and 'mihomo' not in acl['read']['ubus']['luci.eip197']
assert 'mihomo_core' in acl['read']['ubus']['luci.eip197']
with tempfile.TemporaryDirectory() as tmp:
    stats = Path(tmp)/'mi-stats'
    env.update(LOCK=tmp+'/lock', VISION_POLICY=tmp+'/vision', MI_STATS=str(stats), MI_POLICY=tmp+'/mi',
               XR_POLICY=tmp+'/xr', XR_STATS=tmp+'/xrstats',
               POLICY=tmp+'/pw', GUARD=tmp+'/guard', check_core=lambda mi=False: core)
    db.update(mode='auto', tx_mode='native', vision='off')
    driver.update(mode='auto')
    core.update(ok=True, total=2, matched=1, vision=2)
    assert rpc.vision_preference(key='mihomo') == rpc.pair_mode() == 'off off'
    for invalid in ('rx', 'both both ', 'off tx', False, {}, ['both', 'rx']):
        assert rpc.run_locked('mihomo', {'mode': invalid}) == 'invalid'
    assert rpc.set_pair('both rx') == 'mihomo_core'
    core['matched'] = 2
    driver['tls_registered'] = '0'
    assert rpc.set_pair('both off') == 'health'
    assert rpc.set_pair('off both') == 'health'
    assert not rpc.set_pair('rx rx')
    driver['tls_rx_registered'] = '0'
    assert rpc.set_pair('off rx') == 'health'
    driver.update(tls_rx_registered='1', tls_registered='1')
    for mode in rpc.PAIR_MODES:
        assert not rpc.run_locked('mihomo', {'mode': mode})
        assert db['mihomo'] == rpc.pair_mode() == mode
    assert 'xray' in acl['write']['ubus']['luci.eip197'] and 'xray' not in acl['read']['ubus']['luci.eip197']
    assert 'xray_core' in acl['read']['ubus']['luci.eip197']
    assert rpc.pair_mode('xray') == 'off off'
    assert rpc.run_locked('xray', {'mode':'off tx'}) == 'invalid'
    core['matched'] = 1
    assert rpc.run_locked('xray', {'mode':'rx off'}) == 'xray_core'
    core['matched'] = 2
    for mode in rpc.PAIR_MODES:
        assert not rpc.run_locked('xray', {'mode':mode})
        assert db.get('xray','off off') == rpc.pair_mode('xray') == mode
        assert rpc.pair_mode() == 'both both'
    assert not rpc.run_locked('xray', {'mode':'both rx'})
    assert not rpc.vision('rx')
    fail = True
    for action, data in [('xray', {'mode':'rx off'}), ('mihomo', {'mode': 'rx off'}), ('apply', {'mode': 'cpu', 'load': False})]:
        try:
            rpc.run_locked(action, data)
        except OSError:
            pass
        else:
            raise AssertionError('expected UCI failure')
        assert not pending and driver['mode'] == 'auto'
        assert rpc.vision_mode() == 'rx' and rpc.pair_mode() == 'both both'
        assert rpc.pair_mode('xray') == 'both rx'
    fail = False
    assert not rpc.run_locked('apply', {'mode': 'cpu', 'load': False})
    assert rpc.vision_mode() == 'off' and rpc.pair_mode() == 'off off'
    assert not rpc.restore() and rpc.pair_mode() == rpc.pair_mode('xray') == 'off off'
    db['mode'] = 'auto'
    assert not rpc.restore() and rpc.vision_mode() == 'rx' and rpc.pair_mode() == 'both both'
    core['ok'] = False
    assert not rpc.set_pair('off off') and rpc.vision_mode() == 'rx'
    assert rpc.pair_mode('xray') == 'both rx' and not rpc.run_locked('xray', {'mode':'off off'})
    for size in (255, 257):
        stats.write_bytes(bytes(size))
        assert rpc.pair_stats() == {}
    stats.write_bytes(b''.join(i.to_bytes(8, 'little') for i in range(31)) + bytes([255])*8)
    counts = rpc.pair_stats()
    assert counts['tcp']['go_rx'] == '0' and counts['ws']['go_tx'] == '9'
    assert counts['grpc']['kernel_rx'] == '18' and counts['vision']['direct_tx'] == '29'
    assert counts['vision']['fail_tx'] == str(2**64-1)
    assert rpc.pair_stats('xray') == {}
    Path(tmp,'xrstats').write_bytes(bytes(256))
    assert rpc.pair_stats('xray')['vision']['fail_tx'] == '0'
print('PASS Xray and Mihomo ACL, nine policies, boot, CPU suspend, rollback, isolated u64 counters')
