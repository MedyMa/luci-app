"""Synthetic driver, FDB and trunk inputs. Exercise the real Inform and ACK rate paths."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import agent
import mlo_identity as identity


AP = "02:00:00:00:00:01"
OWNER = "02:00:00:00:00:02"
PROFILE = dict(network="staff", bridge="office-AP", vid=73, gateway="192.168.73.1")
STATE = dict(url="http://example.invalid/inform", key="ab" * 16, gcm=True, adopted_mac=AP)
IP = "192.168.73.11"


class Trunk(TestCase):
    def test_live_upper_and_vid(self):
        profile = identity.vlan_profile(dict(vlan_bridge=PROFILE))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            def write(name, text):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(str(text))
            for index, dev in enumerate(("office-AP", "br-wan", "br-wan.73", "eth2"), 10):
                write(dev + "/ifindex", index)
            for dev in ("office-AP", "br-wan"):
                write(dev + "/bridge/vlan_filtering", 0)
            for dev in ("rai0", "br-wan.73", "eth2"):
                write(dev + "/brport/state", 3)
            for dev in ("rai0", "br-wan.73"):
                (root / "office-AP/brif" / dev).mkdir(parents=True)
            (root / "eth2/master").symlink_to(root / "br-wan")
            write("eth2/carrier", 1)
            write("br-wan.73/iflink", 11)
            vlan = {"id": 73, "protocol": "802.1Q"}
            row = dict(ifindex=12, ifname="br-wan.73", master="office-AP",
                       linkinfo=dict(info_kind="vlan", info_data=vlan))
            with patch.object(identity, "_json_rows", return_value=[row]):
                self.assertEqual(identity._vlan_path(profile, root).forwarding, {"rai0"})
                vlan["id"] = 22
                self.assertIsNone(identity._vlan_path(profile, root))
                vlan["id"] = 73
                write("br-wan.73/iflink", 17)
                self.assertIsNone(identity._vlan_path(profile, root))
                write("br-wan.73/iflink", 11)
                (root / "office-AP/brif/other").mkdir()
                self.assertIsNone(identity._vlan_path(profile, root))

    def test_invalid_profile(self):
        for change in (dict(bridge="br-lan"), dict(vid=True), dict(vid=4095),
                       dict(network="lan"), dict(gateway="192.168.1.255"), dict(bridge="../wan")):
            self.assertIsNone(identity.vlan_profile(dict(vlan_bridge={**PROFILE, **change})))


class TaggedInform(TestCase):
    def sample(self, step=1, *, ip=IP, mlo=False, fdb="rai0", changed=False,
               pending=False, stale=False, foreign=False, generation=1, missing_link=False):
        state = dict(STATE, pending=pending)
        radios = {band: dict(name="wifi" + str(i), radio=band, up=False)
                  for i, band in enumerate(("ng", "na", "6e"))}
        aps, first, last = [], {}, {}
        for i, (name, band, channel) in enumerate((("rai0", "na", 40), ("rax0", "6e", 37))):
            if not mlo and i:
                break
            radio = radios[band]
            radio.update(up=True, ifname=name, applied_htmode="EHT80", live_htmode="EHT80", channel=channel)
            link = ("02:00:00:11:00:0" + str(i)) if mlo else OWNER
            sta = dict(mac=link, signal=-52, uptime=100, radio=band, channel=channel,
                       rx_rate=300000, tx_rate=480000, is_11ax=True, ip="192.168.2.80")
            ap = dict(name=name, radio=band, radio_name=radio["name"], up=True, section="ap" + str(i),
                      essid="Office", bssid="02:00:00:22:00:0" + str(i), channel=channel,
                      vlan_primary=True, inform_binding="local", address_device=PROFILE["bridge"],
                      address_network=PROFILE["network"], sta_table=[sta])
            if mlo:
                ap.update(inform_mlo="sae", identity_network=PROFILE["network"])
            else:
                ap["standalone"] = True
            aps.append(ap)
            for dest, n in ((first, step - 1), (last, step)):
                peers = identity.PeerRecords()
                peers[link] = (2 if mlo else 1, OWNER, generation, 7 if mlo else 0)
                peers.has_uplink = True
                if mlo:
                    peers.link_counts[link] = 2
                    if not i:
                        peers.setup.add(link)
                if not i:
                    peers.uplink[link] = (ip, 20, 10, 1)
                peers.metrics[link] = dict(rx_bytes=1000*n, tx_bytes=4000*n, tx_packets=100*n, tx_retries=50*n)
                peers.tx_mpdus[link] = 100*n
                dest[identity._port(ap)] = (20+i, (PROFILE["bridge"], None), 42, peers)
        snap = dict(aps=aps, radios=radios, url=STATE["url"], automatic=False, vlan_bridge=PROFILE)
        if missing_link:
            last.pop(identity._port(aps[-1]))
        census = identity.InformIdentity(sample=lambda ports: last, controller=True)
        census.remember(aps)
        snap["_be14_before"] = {p: (census.ports[p], row) for p, row in first.items()}
        path = identity.VlanPath(identity.vlan_profile(snap), (10, 11, 12, 13), {"rai0", "rax0"})
        addresses = [dict(ifname=PROFILE["bridge"], ifindex=10, addr_info=[])]
        def evidence(*args, **kwargs):
            return ({(PROFILE["bridge"], OWNER, 4): {"192.168.2.80"}} if stale else {}), {}
        with patch.object(agent, "INFORM_IDENTITY", census), patch.object(identity, "runtime_abi", return_value=2), \
                patch.object(identity, "_vlan_path", side_effect=[path, None if changed else path]), \
                patch.object(identity, "_json_rows", return_value=addresses), \
                patch.object(identity, "_l3_evidence", side_effect=evidence), \
                patch.object(identity, "_learned_ports", return_value={(PROFILE["bridge"], OWNER): [(fdb, None, 1)]}), \
                patch("telemetry.interface_counters", return_value={}):
            payload = agent.station_report(snap, state, OWNER if foreign else AP)
        payload["default"] = False
        snap["_be14_sampled"] = step * 2
        return payload, snap

    def test_tagged_wireless_identity_and_ack_window(self):
        activity = agent.LocalActivity()
        first, snap = self.sample()
        row = first["vap_table"][0]["sta_table"][0]
        self.assertEqual((row["mac"], row["ap_mac"], row["vlan"], row["ip"]), (OWNER, AP, 73, IP))
        self.assertEqual(row["bssid"], first["vap_table"][0]["bssid"])
        self.assertEqual((row["essid"], row["radio_name"], row["channel"]), ("Office", "wifi1", 40))
        self.assertTrue(row["active"])
        self.assertNotIn("id", first["vap_table"][0])
        self.assertFalse(snap["_be14_lan"])
        activity.previous = activity.prepare(first, snap, STATE)
        self.assertNotIn("satisfaction", row)
        second, snap = self.sample(2)
        activity.previous = activity.prepare(second, snap, STATE)
        row = second["vap_table"][0]["sta_table"][0]
        self.assertEqual((row["rx_bytes-r"], row["tx_bytes-r"]), (500, 2000))
        self.assertEqual((row["tx_retries_mov"], row["satisfaction_now"]), (50, 88))
        self.assertEqual(second["satisfaction"], 88)
        with patch.object(agent, "write_marker") as write, patch.object(agent, "report_info", return_value={}):
            agent.observe_report({"_type": "noop"}, second, STATE, {}, snap)
            report = write.call_args.args[1]["vlan_report"]
        self.assertEqual((report["network"], report["bridge"], report["vid"]), ("staff", "office-AP", 73))
        self.assertEqual((report["associated"], report["addresses"], report["scored"], report["fresh"]),
                         (1, 1, 1, 1))
        self.assertNotIn(OWNER, str(report))
        self.assertNotIn(IP, str(report))
        self.assertFalse(snap["_be14_lease_ips"])
        self.assertNotIn("_be14_sessions", snap)
        third, snap = self.sample(3, generation=2)
        activity.prepare(third, snap, STATE)
        self.assertNotIn("satisfaction", third["vap_table"][0]["sta_table"][0])

    def test_old_lease_or_wrong_port_never_decorates_wifi(self):
        for opts in (dict(ip="192.168.2.80"), dict(ip=PROFILE["gateway"]), dict(fdb="eth2"), dict(stale=True)):
            payload, _ = self.sample(**opts)
            row = payload["vap_table"][0]["sta_table"][0]
            self.assertEqual(row["ap_mac"], AP)
            self.assertNotIn("ip", row)

    def test_adoption_and_path_guards(self):
        for opts in (dict(changed=True), dict(pending=True), dict(foreign=True)):
            payload, snap = self.sample(**opts)
            self.assertFalse(snap["_be14_tagged"])
            row = payload["vap_table"][0]["sta_table"][0]
            for key in ("ap_mac", "vlan", "active"):
                self.assertNotIn(key, row)

    def test_mld_has_one_owner_and_one_address(self):
        payload, _ = self.sample(mlo=True)
        rows = [s for v in payload["vap_table"] for s in v["sta_table"]]
        self.assertEqual((payload["num_sta"], len(rows)), (1, 2))
        self.assertEqual([s["ip"] for s in rows if "ip" in s], [IP])
        self.assertTrue(all(s["mld_mac"] == OWNER and s["ap_mac"] == AP and s["vlan"] == 73 for s in rows))
        partial, _ = self.sample(mlo=True, missing_link=True)
        self.assertNotIn("num_sta", partial)
        self.assertFalse(any(v.get("sta_table") for v in partial["vap_table"]))
