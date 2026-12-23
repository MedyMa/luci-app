import ast, sys, re, time
from pathlib import Path
from types import SimpleNamespace
def load(path, epochs=None):
    asts=ast.parse(Path(path).read_text())
    names={"status","optional_counters"}
    module=ast.Module(body=[n for n in asts.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[])
    data={}
    def read(path, limit=512):
        return data.get(path,b'')
    env=dict(BASE='/fake',PARAM='/fake/parameters/',POLICY='/fake/policy', TLS_STAT='/fake/tls_stat',
             TX_MODES=('native','batch','ktls','eip'), read=read, re=re, time=time, sampler_epoch=(lambda:next(epochs)) if epochs is not None else (lambda:'epoch'),
             preflight=lambda:'board',inline_counts=lambda:{d:dict(sa=0,stale=0,bytes='0',packets='0') for d in ('tx','rx')}, GUARD='/fake/guard',
             os=SimpleNamespace(path=SimpleNamespace(isdir=lambda _:True,lexists=lambda _:False)))
    exec(compile(module,path,'exec'),env)
    return env["status"],data
path = str(Path(__file__).resolve().parents[1] / 'root/usr/libexec/rpcd/luci.eip197')
if len(sys.argv) > 1:
    path = sys.argv[1]
status,data=load(path)
prefix='/fake/parameters/'
# Legacy files missing => no new zero values.
s=status()
assert 'tls_rx_hw' not in s and 'dma_timeouts' not in s
# Authentic numeric layouts, including zero, precision and distinct scopes.
data[prefix+'tls_rx_stats']=b'1 5 9007199254740993 0 2 1 0\n'
data[prefix+'gcm_queue_stats']=b'0 1 2\n'
data[prefix+'tls_tx_stats']=b'1 9 400 0 0\n'
data[prefix+'gcm_stats']=b'ready 1 2 500 0 0 0 0\n'
s=status()
assert s['tls_rx_registered']=='1' and s['tls_rx_hw']=='5' and s['tls_rx_bytes']=='9007199254740993'
assert s['tls_rx_cpu']=='0' and s['tls_rx_busy']=='2' and s['tls_rx_inline']=='1' and s['tls_rx_bad']=='0'
assert (s['dma_timeouts'],s['quarantines'],s['rx_queue_full'])==('0','1','2')
assert s['tls_hw']=='9' and s['bytes']=='500'
# Registration is not hardware work.
data[prefix+'tls_rx_stats']=b'0 0 0 0 0 0 0\n'
s=status(); assert s['tls_rx_registered']=='0' and s['tls_rx_hw']=='0'
for bad in [b'',b'1 2 3 4 5 6 7',b'2 2 3 4 5 6 7\n',b'1 2 3 -4 5 6 7\n',b'1 2 3 4 5 6 7 8\n',b'1 2 3 4 5 6 18446744073709551616\n',b'1 2 3 4 5 6 1e1\n',b'1 2 3 4 5 6 7\n\n']:
    data[prefix+'tls_rx_stats']=bad
    s=status(); assert 'tls_rx_hw' not in s and s['tls_hw']=='9' and s['rx_queue_full']=='2'
for bad in [b'0 0\n',b'0 0 -1\n',b'0 0 0 1\n',b'0 0 18446744073709551616\n']:
    data[prefix+'gcm_queue_stats']=bad
    assert 'dma_timeouts' not in status()
print('PASS 15 cases: missing, exact ABI, independent TX/RX, zero, malformed/truncated/overflow')

for ep in [(None,None), ('old','new')]:
    st, vals = load(path, iter(ep))
    vals[prefix+'tls_rx_stats']=b'1 5 600 0 0 0 0\n'
    vals[prefix+'gcm_queue_stats']=b'1 2 3\n'
    vals[prefix+'gcm_stats']=b'ready 1 2 500 0 0 0 0\n'
    vals['/fake/tls_stat']=b'TlsTxSw 12\n'
    s=st()
    assert s['state']=='unknown' and s['sa_valid'] is False and s['tx_sw']=='12'
    assert 'tls_rx_hw' not in s and 'epoch' not in s and 'dma_timeouts' not in s and 'bytes' not in s
print('PASS missing or changed driver epoch: per-driver totals withheld; global TLS stats retained')

# Boot and policy checks must keep the r13 read set, including a single epoch read.
def control_read(name, limit=512):
    assert not name.endswith(('tls_rx_stats', 'gcm_queue_stats', 'tls_rx_shared', 'tls_rx_shared_stats'))
    return baseline.get(name, b'')


read_status, baseline = load(path, iter([None]))
baseline[prefix + 'gcm_stats'] = b'ready 1 2 500 0 0 0 0\n'
baseline[prefix + 'prefer_hw'] = b'Y\n'
baseline[prefix + 'managed_stats'] = b'1 1 2 3 4 5 6\n'
read_status.__globals__['read'] = control_read
out = read_status(diagnostics=False)
assert out['mode'] == 'auto' and out['state'] == 'ready' and out['bytes'] == '500'
assert out['sa_valid'] and 'tls_rx_hw' not in out and 'rx_queue_full' not in out
print('PASS control read set and legacy snapshot unchanged')

# Existing driver counters are unsigned 64-bit, including 20-digit valid values.
st, vals = load(path)
vals[prefix+'tls_tx_stats'] = b'1 18446744073709551615 0 0 0\n'
vals[prefix+'gcm_stats'] = b'ready 18446744073709551615 0 0 0 0 0 0\n'
vals[prefix+'managed_stats'] = b'1 18446744073709551615 0 0 0 0 0\n'
vals[prefix+'prefer_hw'] = b'Y\n'
assert st().get('tls_hw') == '18446744073709551615'
assert st().get('enc') == '18446744073709551615'
assert st().get('tx') == '18446744073709551615'
print('PASS u64 diagnostic limits')

# Shared RX is a subset of successful hardware records, never a new total.
for enabled, raw, epochs, valid in [
    (b'Y\n', b'5 9007199254740993\n', ('a', 'a'), True),
    (b'Y\n', b'0 0\n', ('a', 'a'), True),
    (b'Y\n', b'5 41\n', ('a', 'b'), False),
    (b'N\n', b'5 41\n', ('a', 'a'), False),
    (b'', b'5 41\n', ('a', 'a'), False),
    (b'Y\n', b'1 -1\n', ('a', 'a'), False),
    (b'Y\n', b'1 18446744073709551616\n', ('a', 'a'), False),
    (b'Y\n', b'5 41', ('a', 'a'), False),
]:
    snapshot, sample = load(path, iter(epochs))
    sample[prefix+'tls_rx_shared'] = enabled
    sample[prefix+'tls_rx_shared_stats'] = raw
    result = snapshot()
    assert ('shared_rx_records' in result) == ('shared_rx_bytes' in result) == valid
    if valid:
        assert [result['shared_rx_records'], result['shared_rx_bytes']] == raw.decode().split()
print('PASS shared RX capability, lifetime and unsigned counters')
# Range violations never become zero or a valid diagnostic snapshot.
for bad in (b'18446744073709551616', b'99999999999999999999', b'1e19', b'-1'):
    vals[prefix+'tls_tx_stats'] = b'1 ' + bad + b' 0 0 0\n'
    vals[prefix+'gcm_stats'] = b'ready ' + bad + b' 0 0 0 0 0 0\n'
    vals[prefix+'managed_stats'] = b'1 ' + bad + b' 0 0 0 0 0\n'
    vals['/fake/tls_stat'] = b'TlsTxSw ' + bad + b'\n'
    s = st()
    assert s['state'] == 'unknown' and not {'tls_hw','enc','tx','mode','tx_sw'} & s.keys()
print('PASS invalid old counters and global TLS range')
