"""Exercise real rpcd, telemetry and InformIdentity using isolated link observations."""
from contextlib import ExitStack
from copy import deepcopy
from importlib.machinery import SourceFileLoader
from importlib.util import spec_from_loader, module_from_spec
from pathlib import Path
import struct
import subprocess
import unittest
from unittest.mock import patch
import sys

# Put the matching be14-ucg/files on PYTHONPATH, as for test_radio_details.
rpcpath=Path(__file__).resolve().parents[1]/'root/usr/libexec/rpcd/luci.unifi'
sys.path.insert(0,str(rpcpath.parents[2]/'lib/be14-ucg'))
loader=SourceFileLoader('localrpc',str(rpcpath))
rpc=module_from_spec(spec_from_loader(loader.name,loader))
loader.exec_module(rpc)
import mlo_identity as ident
import telemetry

sta1='02:00:00:00:01:01'
sta2='02:00:00:00:01:02'
cfg=dict(inform_url='http://example.invalid/inform',enabled=False,wired_host=False,auto_provision=False,provision_network='wan',management_network='lan')
radios={band:dict(name='wifi'+str(i),radio=band,up=i==1,applied_htmode='EHT80',live_htmode='EHT80') for i,band in enumerate(('ng','na','6e'))}

def trial(kind, mode, detail=None, *, hints=False):
    # Hold the station and BSSID fixed. C uses a mock catalogue match,
    # which proves neither provisioning nor controller ingestion.
    name='rai0'
    net='lan' if kind=='A' else 'wan'
    br='br-'+net
    def station(m,rate):
        return dict(mac=m,rx_wifi=7,tx_wifi=7,rx_rate=rate,tx_rate=0,rx_bytes=0,tx_bytes=440,signal=-65,ip='192.0.2.1',hostname='unscoped')
    ss=[station(sta1,860000)]
    if detail: ss[0]['uptime']=30
    if mode=='duplicate':ss.append(station(sta1,54000))
    if mode=='mixed':ss.append(station(sta2,100000))
    if mode=='zero':ss=[]
    ap=dict(name=name,bssid='02:00:00:01:00:01',essid='test',radio='na',identity_network=net,sta_table=ss)
    if mode=='missing':ap.pop('sta_table')
    snap=dict(radios=radios,aps=[ap],bindings={},wlan_id='',other_ssids={},_be14_overview=True)
    calls=[]
    def census(ports):
        calls.append(len(ports))
        if mode=='loss' and len(calls)>1:return {}
        result={}
        for port in ports:
            peers=ident.PeerRecords()
            for sta in ss:
                m=sta['mac']
                role=0 if mode in ('anonymous','unstable') or m==sta2 else 1
                peers[m]=(role,m if role else None,12+(len(calls)>1 and mode=='generation'),0)
            result[port]=(5,(br,None),17+int(mode=='unstable' and len(calls)>1),peers)
        return result
    inst=ident.InformIdentity(census)
    inst.remember([ap])
    with ExitStack() as st:
        for mod,attr,value in ((ident,'runtime_abi',1 if mode=='old' else 2),(ident,'_l3_evidence',({},{})),(telemetry,'interface_counters',{})):
            st.enter_context(patch.object(mod,attr,return_value=value))
        learned = {'na': {'test': 'fixture-only'}} if kind=='C' else {}
        for attr,value in dict(settings=cfg,ubus={},state_for={'report_wlans':learned},network_interfaces={},controller_route=None,
                          provision_uplinks=({},None),wired_uplink={},controller_bridge_error=None,
                          local=deepcopy(snap),load_ports=inst.ports,save_ports=None,load_sources={},save_sources=None,
                          StrictIdentity=inst,radio_signals={}).items():
            st.enter_context(patch.object(rpc,attr,return_value=value))
        # Exercise ownership paths with a local fixture. No controller record or ID is synthesized.
        if hints:
            for attr in ('ubus', 'wired_uplink', 'controller_bridge_error', 'inform_receipt', 'wired_host_status',
                         'station_mode', 'sampled_rate_issues', 'sampled_widths', 'local_raw_rates', '_management_status'):
                st.enter_context(patch.object(rpc, attr, side_effect=AssertionError(attr)))
            return rpc.station_hints()
        r=rpc.status(client_details=bool(detail))
        if detail:
            return r
    row=next(x for x in r['radios'] if x['band']=='na')
    assert row['aps'][0]['matched']==(kind=='C')
    assert 'id' not in row['aps'][0]
    rows=r['clients']
    if mode=='zero':
        assert r['total']==row.get('links')==0 and not rows
    elif mode in ('missing','loss','duplicate','generation','unstable'):
        assert not rows and r['total'] is None and row.get('links') is None,(mode,r)
    elif mode=='old':
        assert r['total'] is None and len(rows)==1 and rows[0]['raw_verified'] is False
    else:
        assert len(calls)==2
        if mode in ('anonymous','mixed'):
            a,=[c for c in rows if c.get('raw_link')]
            assert a['raw_verified'] and a['rx_rate']==(100000 if mode=='mixed' else 860000)
            assert not set(a)&{'tx_rate','rx','tx','ip','mld_mac','name','model','hostname','model_revision'}
            assert row['links']==len(ss) and r['total'] is None
        if mode in ('verified','mixed'):
            a,=[c for c in rows if not c.get('raw_link')]
            assert a['rx_rate']==860000 and a.get('tx_rate') is None and not a.get('ip') and not a.get('name')
            if mode=='verified':
                assert r['total']==1 and row.get('links')==1 and a.get('rx')==0


class BridgeEvidence(unittest.TestCase):
    def read(self, *rows):
        data = b"FDB1" + b"".join(rows)
        names = {1: "br-lan", 2: "rai0", 3: "br-guest", 4: "ra0"}
        with patch.object(ident.subprocess, "check_output", return_value=data), \
                patch.object(ident.socket, "if_indextoname", side_effect=names.__getitem__):
            return ident._learned_ports()

    def entry(self, bridge=3, port=2, vid=0, age=2):
        return struct.pack("=IIHH6s2x", bridge, port, vid, age, bytes.fromhex(sta1.replace(":", "")))

    def test_vlan_upper_and_pvid_are_distinct(self):
        ports = self.read(self.entry(), self.entry(bridge=1, vid=30))
        self.assertEqual(ports["br-guest", sta1], [("rai0", None, 2)])
        self.assertEqual(ports["br-lan", sta1], [("rai0", 30, 2)])
        args = (("192.0.2.10", 3), ports)
        self.assertIsNone(ident._cache_hint(*args, ("br-guest", 30), sta1, "rai0", 60))
        self.assertEqual(ident._cache_hint(*args, ("br-guest", None), sta1, "rai0", 60), args[0][0])

    def test_ambiguous_stale_and_incomplete_dumps(self):
        good = self.entry()
        for conflict in (good, self.entry(port=4), self.entry(vid=30), self.entry(port=0, age=65535)):
            for rows in ((good, conflict), (conflict, good)):
                self.assertEqual(self.read(*rows)["br-guest", sta1], [None])
        for invalid in (self.entry(age=300), self.entry(vid=4095), self.entry(port=0)):
            self.assertEqual(self.read(invalid)["br-guest", sta1], [None])
        self.assertEqual(self.read(good, good[:-1]), {})
        with patch.object(ident.subprocess, "check_output", side_effect=subprocess.CalledProcessError(
                1, "mtwifi-fdb", output=b"FDB1" + good)) as read:
            self.assertEqual(ident._learned_ports(), {})
            read.assert_called_once()


class MloCapabilities(unittest.TestCase):
    def test_only_complete_same_association(self):
        owner = '02:00:00:00:10:01'
        before, rows = {}, {}
        for i, link in enumerate((sta1, sta2)):
            name, bssid = 'ra' + str(i), '02:00:00:01:00:0' + str(i)
            peers = ident.PeerRecords()
            peers[link] = (2, owner, i+1, 8)
            peers.link_counts[link] = 2
            if i == 0:
                peers.setup.add(link)
            before[name, bssid, 'ssid', ('na','6e')[i]] = ('lan', (i+1, 'br-lan', 7, peers))
            rows[name] = [dict(link_mac=link, mld_mac=owner, bssid=bssid, cookie=7,
                generation=i+1, ticket=8, setup=i == 0, link_id=i*2, valid_links=5,
                active_links=1, nstr_bitmap=0, tid_map_dl=0 if i else 255,
                tid_map_ul=0 if i else 255, epcs_capable=True)]
        def snapshot():
            return rpc._mlo_details(before, rows.get)
        members, info = snapshot()[owner]
        self.assertEqual(members, {('ra0', sta1), ('ra1', sta2)})
        self.assertEqual(info['capabilities'], ['EPCS'])
        self.assertEqual([item['enabled'] for item in info['links']], [True, False])
        for key, value in dict(cookie=9, ticket=7, generation=1, link_id=0, active_links=5,
                               valid_links=4, setup=True, bssid=owner).items():
            with patch.dict(rows['ra1'][0], {key:value}):
                self.assertEqual(snapshot(), {}, key)
        rows['ra1'] = []
        self.assertEqual(snapshot(), {})


class LocalTelemetry(unittest.TestCase):
    def test_station_hints_keep_census_without_management_probes(self):
        for kind in ('A', 'B', 'C'):
            rows = trial(kind, 'verified', hints=True)
            self.assertEqual(rows[sta1.upper()]['ifname'], 'rai0')
            self.assertEqual(rows[sta1.upper()]['source_mac'], sta1.upper())
        self.assertEqual(list(trial('A', 'mixed', hints=True)), [sta1.upper()])
        for mode in ('loss', 'duplicate', 'generation', 'anonymous', 'old'):
            self.assertEqual(trial('A', mode, hints=True), {})

    def test_current_association_only(self):
        for kind in ['A','B','C']:
            r=trial(kind,'verified',True)
            c,=r['clients']
            self.assertEqual(c['association_s'],30)
        for mode in ['loss','old','mixed','anonymous','generation']:
            r=trial('A',mode,True)
            self.assertFalse(any('association_s' in c for c in r['clients']))

    def test_receipt_clock_step(self):
        # Age is sampled after the receipt read. A backwards step may
        # invalidate even a receipt that was current when read.
        with ExitStack() as stack:
            for attr, value in dict(settings=cfg, ubus={}, network_interfaces={},
                                    controller_route=None, provision_uplinks=({}, None),
                                    state_for={'key': b'paired'}, wired_uplink={},
                                    inform_mac=sta1, contact_record=None,
                                    load_ports={}, interface=False).items():
                stack.enter_context(patch.object(rpc, attr, return_value=value))
            stack.enter_context(patch.object(rpc, 'StrictIdentity', None))
            stack.enter_context(patch.object(rpc, 'local', side_effect=OSError()))
            for now, stamp, age in [(1000,1001,None), (float('inf'),1000,None),
                                    (float('nan'),1000,None), (1000,False,None),
                                    (1000,0,None), (1000,None,None), (1000,1000,0),
                                    (1120,1000,120), (1121,1000,121)]:
                receipt = dict(mac=sta1, last_inform=stamp)
                with self.subTest(now=now, stamp=stamp), \
                        patch.object(rpc, 'inform_receipt', return_value=receipt), \
                        patch.object(rpc.time, 'time', return_value=now):
                    result = rpc.status()
                    self.assertTrue(result['radio_error'])
                    self.assertEqual(result.get('inform_age'), age)
                    self.assertEqual('last_inform' in result, age is not None)

    def test_status(self):
        for path in ('A','B','C'):
            for mode in ('verified','zero','anonymous','mixed','duplicate',
                         'loss','unstable','generation','missing','old'):
                with self.subTest(path=path, mode=mode):
                    trial(path, mode)


if __name__=='__main__':
    unittest.main()
