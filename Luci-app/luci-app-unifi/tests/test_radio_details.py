"""Exercise the rpcd status projection with the matching be14-ucg on PYTHONPATH."""
from contextlib import ExitStack
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch

loader = SourceFileLoader("unifi_rpc", str(Path(__file__).resolve().parents[1] / "root/usr/libexec/rpcd/luci.unifi"))
rpc = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(rpc)


class RadioDetails(TestCase):
    def test_status_reads_details_only_on_request_and_keeps_zeroes(self):
        radios = {band: dict(radio=band, name=name, up=True, applied_htmode="EHT40", live_htmode="EHT40")
                  for band, name in zip(("ng", "na", "6e"), ("wifi0", "wifi1", "wifi2"))}
        local_bss = dict(name="ra1", section="guest", radio="ng", essid="Guest", sta_table=[],
                         multi_user={"ofdma_dl": False, "mumimo_ul": True}, key="private")
        snap = dict(radios=radios, aps=[local_bss], bindings={}, wlan_id="", other_ssids={})
        cfg = dict(inform_url="", enabled=False, wired_host=False, auto_provision=False,
                   provision_network="wan", management_network="lan")
        with ExitStack() as mocks:
            for name, result in dict(settings=cfg, ubus={}, network_interfaces={}, controller_route=None,
                                     provision_uplinks=({}, None), wired_uplink={}, controller_bridge_error=None).items():
                mocks.enter_context(patch.object(rpc, name, return_value=result))
            read = mocks.enter_context(patch.object(rpc, "local", return_value=snap))
            sample = mocks.enter_context(patch.object(rpc, "associated_tx_retries", return_value={"ra1": 0}))
            mocks.enter_context(patch("telemetry.interface_counters", return_value={"ra1": {"rx_dropped": 0, "rx_bytes": 42}}))
            base = rpc.status()["radios"][0]["aps"][0]
            self.assertEqual(base["rx"], 42)
            self.assertNotIn("multi_user", base)
            sample.assert_not_called()
            read.assert_called_with("overview", provision_network="wan", radio_details=False)
            detail = rpc.status(True)["radios"][0]["aps"][0]
            read.assert_called_with("overview", provision_network="wan", radio_details=True)
            self.assertEqual(detail["multi_user"], local_bss["multi_user"])
            self.assertEqual((detail["rx_dropped"], detail["tx_dropped"], detail["sta_tx_retries"]), (0, None, 0))
            self.assertNotIn("key", detail)
            report = rpc.wireless_report(snap, {})["vap_table"][0]
            self.assertNotIn("multi_user", report)
            self.assertNotIn("key", report)


if __name__ == "__main__":
    main()
