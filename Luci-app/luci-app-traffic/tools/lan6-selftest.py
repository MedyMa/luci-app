#!/usr/bin/env python3
"""Run real Traffic scans in a temp directory. No networking or nft access."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import tempfile

src = Path(os.environ.get('TRAFFIC_SRC', Path(__file__).resolve().parents[1] / 'root/usr/share/traffic')).resolve()
collector = (src / 'collector.sh').read_text().rsplit('\nrun\n', 1)[0]
gua = 'inet6 2001:db8:1:42::1/64 scope global'
ula = 'inet6 fd00:2:3:ab10::1/60 scope global'
g, u = '2001:db8:1:42::a', 'fd00:2:3:ab1f::b'
sib, outside = '2001:db8:1:43::a', 'fd00:2:3:ab20::a'
wan = '2001:db8:5::c'
local = '2001:db8:5::1'
conflict = '2001:db8:1:42::5'
expand = lambda a: ipaddress.IPv6Address(a).exploded


def scan(name, rounds, override=''):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        script = collector + """
UCI=/bin/false
ip() {
    case "$*" in
      "-6 addr show dev br-lan"*) cat addr$i; [ ! -e fail$i ] ;;
      "-6 neigh show"*)
        echo "$i" >>calls
        [ ! -f error$i ] || return 1
        [ ! -f empty$i ] || return 0
        cat neigh
        if [ -f extra$i ]; then cat extra$i; fi
        [ ! -f partial$i ] ;;
      "addr show scope global") cat local$i ;;
    esac
}
ACCT_ON=0
CFG_LAN4=192.168.1.
i=1
echo 0 > router.tsv
: >clients.tsv
load_config
"""
        (path / 'neigh').write_text(''.join(f'{a} dev {dev} lladdr 02:00:00:00:00:01 {state}\n'
            for a, dev, state in [(g,'br-lan','REACHABLE'),(u,'br-lan','STALE'),(sib,'br-lan','REACHABLE'),
                                  ('2001:db8:1:42::5','wan','STALE'),('fd00:2:3:ab11::8','br-lan','FAILED')]))
        for i, (addresses, pairs, expected) in enumerate(rounds, 1):
            (path / f'addr{i}').write_text('\n'.join(addresses) + '\n')
            if 'fail' in addresses:
                (path / f'fail{i}').touch()
            if name in ('loss','dual'):
                if i in (1,4):
                    (path / f'extra{i}').write_text(f'{g} dev wan lladdr 02:00:00:00:00:02 REACHABLE\n')
                elif i in (2,3,5):
                    (path / ({2:'error',3:'partial',5:'empty'}[i]+str(i))).touch()
            if name == 'conflict' and i in (2,3):
                dev = 'wan' if i == 2 else 'br-lan'
                (path / f'extra{i}').write_text(f'{g} dev {dev} lladdr 02:00:00:00:00:02 REACHABLE\n')
            (path / f'local{i}').write_text('' if name == 'withdraw' and i == 2 else
                f'2: wan@eth0: <UP>\n    inet6 {local}/64 scope global\n')
            lines = []
            for j, (a, b) in enumerate(pairs):
                a, b = expand(a), expand(b)
                lines.append(f'ipv6 10 tcp 6 99 ESTABLISHED src={a} dst={b} sport=123 dport=443 bytes={120*i} '
                             f'src={b} dst={a} sport=443 dport=123 bytes={340*i} traffic_id={j+1}\n')
            (path / f'ct{i}').write_text(''.join(lines))
            script += f"""
i={i}
echo {10*i} >uptime
CT=ct$i
if command -v refresh_lan6 >/dev/null; then refresh_lan6; fi
acct_hosts >hosts$i
publish_live_env
cp live.env env$i
poll_ct
WINDOW_FILE=window$i
classify || exit 1
cp conntrack.json status$i
cp router.tsv router$i
cp clients.tsv clients$i
echo "$CFG_LAN6" >prefix$i
"""
        subprocess.run(['sh'], input=script, text=True, check=True, cwd=tmp,
                       env=dict(PATH=os.environ['PATH'], STATE_DIR=tmp, SELF_DIR=str(src),
                                TRAFFIC_LAN6=override, TRAFFIC_PROC_UPTIME='uptime', TRAFFIC_ARPFILE='/dev/null',
                                TRAFFIC_CT_CLOSED='/dev/null'))
        router = clients = unknown = total = 0
        for i, (_, pairs, expected) in enumerate(rounds, 1):
            st = json.loads((path / f'status{i}').read_text())
            got = (path / f'window{i}').read_text().splitlines()
            hosts = (path / f'hosts{i}').read_text().split()
            print(name, i, (path / f'prefix{i}').read_text().strip(), hosts, got, flush=True)
            if name in ('loss','dual'):
                print('NEIGH',name,i,st['attribution'],flush=True)
                if not os.environ.get('BASELINE'):
                    live=(path / f'env{i}').read_text().splitlines()
                    veto=next(row[6:].strip() for row in live if row.startswith('VETO6='))
                    assert (veto=='all') == (i in (2,3))
                    assert (expand(g) in veto.split()) == (i in (1,4))
                    assert set(hosts) == ({u} if i in (1,4) else {g,u} if i==6 else set()),hosts
                    assert len((path/'calls').read_text().splitlines())==len(rounds)+1
            if os.environ.get('BASELINE'):
                continue
            bill = st['attribution']
            rb = 920 if name == 'self' else 460 if (name == 'mixed' or name == 'withdraw' and i != 2) else 0
            cb = 460 if name == 'intra' else sum(expected)
            observed = len(pairs)*460
            ub = observed - cb - rb
            assert bill == dict(observed_bytes=observed, client_bytes=cb, router_bytes=rb,
                unknown_bytes=ub, unknown_orig=ub//460*120, unknown_reply=ub//460*340,
                coverage='partial' if ub else 'classified'), bill
            router += rb
            clients += cb
            unknown += ub
            total += observed
            actual = int((path / f'router{i}').read_text())
            billed = sum(int(r.split()[1]) for r in (path / f'clients{i}').read_text().splitlines())
            print('CHECK', name, i, 'router', actual, 'clients', billed, 'unknown', unknown, 'total', total)
            assert actual == router and billed == clients and actual+billed+unknown == total
            if name=='conflict':
                assert (g in hosts) == (i not in (2,3))
            assert st['sample_mono_ms'] == 10000*i and (i == 1 or st['interval_ms'] == 10000), st
            assert got[-1] == '#totals\t%d\t%d' % expected, got
            if name == 'rotate':
                assert st['lan6_missing'] == (i in (4,5,6))
            if name == 'both':
                assert set(hosts) == {g, u}
                assert {line.split('\t')[0] for line in got[:-1]} == {expand(g), expand(u)}
                assert all(line.endswith('\t120\t340') for line in got[:-1])


for addrs in ([gua, ula], [ula, gua]):
    for a in (g, u, sib, outside):
        scan(a, [(addrs, [(a,wan)], (120,340) if a in (g,u) else (0,0))])
scan('both', [(addrs, [(g,wan),(u,wan),(sib,wan),(outside,wan)], (240,680))
              for addrs in ([gua,ula],[ula,gua,gua])])
scan('rotate', [([gua], [(g,wan)], (120,340)),
                ([ula], [(g,wan)], (0,0)),
                ([gua], [(g,wan)], (120,340)),
                ([gua,'valid_lft 0sec preferred_lft 0sec'], [(g,wan)], (0,0)),
                ([gua,'fail'], [(g,wan)], (0,0)),
                ([], [(g,wan)], (0,0)),
                ([gua], [(g,wan)], (120,340))])
scan('loss', [([gua,ula], [(g,wan)], (0,0) if i<=4 else (120,340)) for i in range(1,7)])
scan('dual', [([gua,ula], [(g,wan),(u,wan)], pair) for pair in
              [(120,340),(0,0),(0,0),(120,340),(240,680),(240,680)]])
scan('mixed', [([gua,ula], [(g,wan),(local,wan),(sib,wan),(conflict,wan)], (120,340))])
scan('withdraw', [([gua], [(local,wan)], (0,0))]*3)
scan('conflict', [([gua], [(g,wan)], expected) for expected in ((120,340),(0,0),(0,0),(120,340))])
scan('reverse-unknown', [([ula], [(wan,g)], (0,0))])
scan('expired-own', [([gua,'valid_lft 0sec preferred_lft 0sec'], [('2001:db8:1:42::1',wan)], (0,0))])
scan('inbound', [([gua,ula], [(wan,u)], (340,120))])
scan('self', [([gua,ula], [('2001:db8:1:42::1',wan), ('fd00:2:3:ab10::1',wan)], (0,0))])
scan('intra', [([gua,ula], [(g,u)], (0,0))])
scan('manual', [([], [(g,wan),(u,wan),(sib,wan)], (240,680))], '2001:db8:1:42: fd00:2:3:ab10::/60')
scan('invalid', [([gua+' tentative',ula+' dadfailed','inet6 fe80::1/64 scope link'],
                  [(g,wan),(u,wan),('fd00::9',wan)], (0,0))])
scan('retiring', [([gua+' deprecated','valid_lft 60sec preferred_lft 0sec'], [(g,wan)], (120,340))])
scan('bit61', [(['inet6 2001:db8:1:42::1/61 scope global'],
                [('2001:db8:1:47::a',wan),('2001:db8:1:48::a',wan)], (120,340))])
if not os.environ.get('BASELINE'):
    with tempfile.TemporaryDirectory() as tmp:
        script = collector + """
UCI=/bin/false
ip() { :; }
load_config
uci_get() { echo 1; }
hnat_accounting() { return 1; }
acct_available() { return 0; }
acct_sync() { return 0; }
acct_read() {
    n=120
    [ "$1" != post ] || n=340
    printf '2001:db8:1:42::a\\t%s\\n2001:db8:1:43::a\\t999\\n' "$((i*n))"
}
CT_CONTIGUOUS=1
for i in 1 2 3 4 5; do
    CFG_VETO6=
    case $i in 3|4) CFG_VETO6=all ;; esac
    CFG_LAN6=2001:db8:1:42::1/64
    [ "$i" != 2 ] || CFG_LAN6=
    read_client_counters || exit 1
    [ "$ACCT_ON" = 1 ] || exit 1
    cat clients.tsv
done
"""
        out = subprocess.check_output(['sh'], input=script, text=True, cwd=tmp,
                                      env=dict(PATH=os.environ['PATH'], STATE_DIR=tmp, SELF_DIR=str(src)))
        assert out.splitlines() == [f'{expand(g)}\t{460*i}\t{340*i}\t{120*i}' for i in (1,1,1,1,2)], out
        print('PASS retained nft rules, suppressed gap, no lifetime replay',out)
