"""Exercise the rpcd status projection with the matching be14-ucg on PYTHONPATH."""
from contextlib import ExitStack
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import patch

root = Path(__file__).resolve().parents[1] / "root/usr"
sys.path.insert(0, str(root / "lib/be14-ucg"))
import luci_retries

loader = SourceFileLoader("unifi_rpc", str(root / "libexec/rpcd/luci.unifi"))
rpc = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(rpc)


class RadioDetails(TestCase):
    def test_status_reads_details_only_on_request_and_keeps_zeroes(self):
        radios = {band: dict(radio=band, name=name, up=True, applied_htmode="EHT40", live_htmode="EHT40")
                  for band, name in zip(("ng", "na", "6e"), ("wifi0", "wifi1", "wifi2"))}
        local_bss = dict(name="ra1", section="guest", radio="ng", essid="Guest", sta_table=[],
                         multi_user={"ofdma_dl": False, "mumimo_ul": True}, mlo_enabled=True, key="private")
        snap = dict(radios=radios, aps=[local_bss], bindings={}, wlan_id="", other_ssids={})
        cfg = dict(inform_url="", enabled=False, wired_host=False, auto_provision=False,
                   provision_network="wan", management_network="lan")
        with ExitStack() as mocks:
            for name, result in dict(settings=cfg, ubus={}, network_interfaces={}, controller_route=None,
                                     provision_uplinks=({}, None), wired_uplink={}, controller_bridge_error=None).items():
                mocks.enter_context(patch.object(rpc, name, return_value=result))
            read = mocks.enter_context(patch.object(rpc, "local", return_value=snap))
            sample = mocks.enter_context(patch.object(rpc, "station_retries", return_value={}))
            mocks.enter_context(patch("telemetry.interface_counters", return_value={"ra1": {"rx_dropped": 0, "rx_bytes": 42}}))
            base = rpc.status()["radios"][0]["aps"][0]
            self.assertEqual(base["rx"], 42)
            self.assertNotIn("multi_user", base)
            self.assertNotIn("mlo_enabled", base)
            sample.assert_not_called()
            read.assert_called_with("overview", provision_network="wan", radio_details=False)
            radios["6e"].update(puncture_config=15, mlo_policy=dict(eht_eml_timeout=0, eht_t2lm=2, unrelated=1))
            result = rpc.status(True)["radios"]
            six = next(r for r in result if r["band"] == "6e")
            self.assertEqual(six["mlo_policy"], {"eht_eml_timeout": 0})
            self.assertEqual(six["puncture_config"], 15)
            detail = result[0]["aps"][0]
            read.assert_called_with("overview", provision_network="wan", radio_details=True)
            self.assertEqual(detail["multi_user"], local_bss["multi_user"])
            self.assertIs(detail["mlo_enabled"], True)
            local_bss["mlo_enabled"] = "0"
            self.assertIs(rpc.status(True)["radios"][0]["aps"][0]["mlo_enabled"], False)
            self.assertEqual((detail["rx_dropped"], detail["tx_dropped"], detail["sta_tx_retries"]), (0, None, 0))
            self.assertNotIn("key", detail)
            report = rpc.wireless_report(snap, {})["vap_table"][0]
            self.assertNotIn("multi_user", report)
            self.assertNotIn("mlo_enabled", report)
            self.assertNotIn("key", report)
            a, b = "02:00:00:00:00:01", "02:00:00:00:00:02"
            sample.return_value = {("ra1", a): 42, ("ra1", b): 0}
            local_bss["sta_table"] = [{"mac": a}, {"mac": b}]
            clients = rpc.status(client_details=True)
            self.assertEqual([s["tx_retries"] for s in clients["clients"]], [42, 0])
            self.assertNotIn("multi_user", clients["radios"][0]["aps"][0])
            self.assertEqual(rpc.status(True)["radios"][0]["aps"][0]["sta_tx_retries"], 42)
            del sample.return_value["ra1", a]
            self.assertIsNone(rpc.status(True)["radios"][0]["aps"][0]["sta_tx_retries"])
            del local_bss["sta_table"]
            self.assertIsNone(rpc.status(True)["radios"][0]["aps"][0]["sta_tx_retries"])

    def test_driver_table_uses_the_mpdu_column_and_a_single_header(self):
        mac = "02:00:00:00:00:01"
        header = r"\x0a\x0aMAC  AID TxPackets RxPackets TXFail TXMpduRetry TXMsduRetry TxMsduDrop TxBytes RxBytes TP(Tx) TP(Rx)"
        row = f"{mac} 1 8000 400 8 3428 4749 140 30000 20000 0 Mbps 0 Mbps"
        self.assertEqual(luci_retries.table_counts([row, header, row], {mac}), {mac: 3428})
        self.assertEqual(luci_retries.table_counts([header, row, header, row], {mac}), {})
        self.assertEqual(luci_retries.table_counts([header, row, row], {mac}), {})
        self.assertEqual(luci_retries.table_counts([header, row], set()), {})
        self.assertEqual(luci_retries.table_counts([header, row.replace("3428", "-")], {mac}), {})

    def test_cached_samples_require_the_same_association(self):
        mac = "02:00:00:00:00:01"
        vaps = [{"radio": "na", "name": "rai1", "sta_table": [{"mac": mac, "uptime": 300}]}]
        with TemporaryDirectory() as tmp, patch.object(luci_retries, "CACHE", str(Path(tmp) / "cache")), \
                patch.object(luci_retries, "station_counters", return_value={}), \
                patch.object(luci_retries, "driver_table", side_effect=[{mac: 14}, {mac: 0}]) as table, \
                patch.object(luci_retries.time, "monotonic", side_effect=[500, 515, 520, 561]):
            self.assertEqual(luci_retries.station_retries(vaps), {("rai1", mac): 14})
            self.assertEqual(luci_retries.station_retries(vaps), {("rai1", mac): 14})
            vaps[0]["sta_table"][0]["uptime"] = 1
            self.assertEqual(luci_retries.station_retries(vaps), {})
            self.assertEqual(luci_retries.station_retries(vaps), {("rai1", mac): 0})
            self.assertEqual(table.call_count, 2)
            vaps.append(dict(vaps[0], name="rai2"))
            self.assertEqual(luci_retries.station_retries(vaps), {})


if __name__ == "__main__":
    main()
