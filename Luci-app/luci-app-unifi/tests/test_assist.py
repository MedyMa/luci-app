"""Offline tests for the optional UniFi accounting worker. No router is accessed."""

import ipaddress as ip
import json
import os
import runpy
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import luci_assist as a

MAC = "02:00:00:00:00:01"
OTHER = "02:00:00:00:00:02"
RPC = Path(__file__).resolve().parents[1] / "root/usr/libexec/rpcd/luci.unifi"


def data():
    return {
        "schema": 1,
        "source": "conntrack",
        "coverage": "limited",
        "start": 90,
        "end": 100,
        "expires": 160,
        "interval_ms": 10000,
        "sample_mono_ms": 50000,
        "up": 39,
        "down": 61,
        "ct_sources": {
            "schema": 1,
            "coverage": "partial",
            "up": {"software": 8, "ppe_written": 30, "unknown": 1},
            "down": {"software": 10, "ppe_written": 50, "unknown": 1},
        },
        "rows": [
            {
                "up": 20,
                "down": 35,
                "mac": MAC,
                "device": "Guest",
                "evidence": "flow_hint",
                "application": "GitHub",
                "site": "hidden.test",
            },
            {
                "up": 13,
                "down": 20,
                "mac": MAC,
                "evidence": "transport",
                "protocol": "SSL/TLS",
            },
            {
                "up": 2,
                "down": 5,
                "mac": MAC,
                "evidence": "client_dns",
                "application": "GitHub",
            },
            {
                "up": 4,
                "down": 1,
                "mac": OTHER,
                "evidence": "unconfirmed",
                "application": "discard",
            },
        ],
    }


def neighbour(addr, hw=MAC):
    return {"dst": addr, "lladdr": hw, "state": ["REACHABLE"]}


def report():
    return {
        "ms": 1000,
        "total": 99,
        "npu": 1,
        "cpu": 1,
        "records": 2,
        "skipped": 1,
        "unknown": 2,
        "missed": 3,
        "lan": True,
    }


class Assist(unittest.TestCase):
    def test_accounting(self):
        metrics, devices = a.window(data(), 102, 52000)
        self.assertEqual(metrics["total"], 100)
        self.assertEqual(metrics["skipped"], 5)
        self.assertEqual(metrics["writeback"], 80)
        self.assertEqual(list(devices), [MAC])
        self.assertEqual(devices[MAC]["apps"], [("GitHub", 62), ("SSL/TLS", 33)])
        self.assertNotIn("hidden.test", json.dumps(devices))
        self.assertEqual(a.window(data(), 102, 52000)[1], devices)

    def test_clock_and_conservation(self):
        for changes in [
            {"up": True},
            {"up": 44},
            {"end": 110},
            {"schema": True},
            {"sample_mono_ms": 100},
            {"expires": 101},
            {"interval_ms": 1},
            {"rows": [{}] * 50},
        ]:
            with self.assertRaises(ValueError):
                a.window({**data(), **changes}, 102, 52000)
        d = data()
        d["ct_sources"]["up"]["ppe_written"] = 100
        self.assertNotIn("writeback", a.window(d, 102, 52000)[0])

    def test_router_and_delegation(self):
        lan = [ip.ip_interface("192.168.2.1/24"), ip.ip_interface("fd10::1/60")]
        clients = {"192.168.2.138": [4, 10], "fd10:0:0:5::1": [13, 69]}
        rules = [{"dst": "fd10:0:0:4::/62", "gateway": "fe80::1"}]
        base = [neighbour("192.168.2.138"), neighbour("fe80::1")]
        before = a.routes(base, rules)
        result, owners = a.hardware(report(), clients, before, before, lan)
        self.assertEqual(owners, {MAC: [17, 79]})
        self.assertEqual(result["skipped"], 3)
        self.assertEqual(result["npu"], 1)
        for after in (
            a.routes(base, []),
            a.routes(base, [*rules, {"dst": "fd10:0:0:5::/64"}]),
            a.routes([base[0], neighbour("fe80::1", OTHER)], rules),
        ):
            self.assertEqual(
                a.hardware(report(), clients, before, after, lan)[1], {MAC: [4, 10]}
            )
        for changes in [
            {"total": 100},
            {"cpu": 40},
            {"cx0_disabled": True},
            {"ms": 0},
            {"npu": True},
        ]:
            with self.assertRaises(ValueError):
                a.hardware({**report(), **changes}, clients, before, before, lan)

    def test_longest_prefix_and_conflict(self):
        neighbours = [neighbour("fe80::1"), neighbour("fe80::2", OTHER)]
        broad = {"dst": "fd10::/48", "gateway": "fe80::1"}
        narrow = {"dst": "fd10:0:0:5::/64", "gateway": "fe80::2"}
        client = ip.ip_address("fd10:0:0:5::1")
        for rules in ([broad, narrow], [narrow, broad]):
            table = a.routes(neighbours, rules)
            self.assertEqual(a.owner_for(client, table), OTHER)
            self.assertEqual(a.owner_for(ip.ip_address("fd10:0:0:6::1"), table), MAC)
            for block in ({"dst": narrow["dst"]}, dict(narrow, gateway="fe80::1")):
                self.assertIsNone(a.owner_for(client, a.routes(neighbours, [*rules, block])))

    def test_unavailable_paths_skip_binding_commands(self):
        with patch.object(a, "bindings", side_effect=AssertionError), patch.object(a, "addresses", return_value=[]) as addresses:
            for mode in ("isolated", "conflict", "normal"):
                with self.assertRaises(ValueError):
                    a.observe({"service": Mock(return_value=(mode, None))})
            addresses.assert_called_once_with()

    def test_hardware_ownership(self):
        before = a.routes([neighbour("192.168.2.138")], [])
        for addr in ("192.168.2.138", "192.168.2.1", "192.168.1.2"):
            after = a.routes([neighbour(addr, OTHER)], [])
            stats, owners = a.hardware(
                report(),
                {addr: [20, 76]},
                before,
                after,
                [ip.ip_interface("192.168.2.1/24")],
            )
            self.assertEqual(stats["skipped"], 99)
            self.assertFalse(owners)

    def test_normal_reuses_dpdk_load_guard(self):
        from unittest.mock import mock_open

        api = {
            "live_load": Mock(return_value=None),
            "PPE_WINDOW": "/mock",
            "ppe_window": Mock(return_value=report()),
        }
        with (
            patch("builtins.open", mock_open(read_data="sample")),
            patch.object(a.fcntl, "ioctl"),
            patch.object(a.time, "sleep"),
        ):
            self.assertEqual(a.sample(api, "normal", None, ["lan"]), (report(), {}))
            api["live_load"].assert_called_once_with()
            # Unavailable load disallows NPU batches in DPDK, without inventing a zero load.
            self.assertEqual(
                api["ppe_window"].call_args.args, ("sample", None, ["lan"])
            )
            self.assertFalse(api["ppe_window"].call_args.kwargs["flow"]["enabled"])

    def test_busy_and_monitor(self):
        current = Mock(
            return_value={
                "age_ms": 20,
                "stats": {"ppe_delta": report()},
                "client_bytes": {},
            }
        )
        with patch("builtins.open", side_effect=AssertionError):
            self.assertEqual(
                a.sample({"current_sample": current}, "monitor", 11, [])[0],
                report(),
            )
            with self.assertRaises(ValueError):
                a.sample({}, "isolated", 11, [])
        current.return_value["age_ms"] = 5000
        with self.assertRaises(ValueError):
            a.sample({"current_sample": current}, "monitor", 11, [])

    def test_packaged_observation_contract(self):
        shared = RPC.parents[5] / "luci-app-dpdk/root/usr/libexec/rpcd/luci.dpdk"
        vendor = os.environ.get("DPDK_CONTROL_FIXTURE")
        for script in ([shared, Path(vendor)] if vendor else [shared]):
            with self.subTest(script=script), patch.object(a, "DPDK", script):
                self.assertTrue(script.is_file())
                api = a.observation_api()
                self.assertIsNotNone(api)
                self.assertEqual(api["PPE_WINDOW"], "/sys/kernel/debug/hnat/flow_deltas")

    def test_installed_dpdk_layouts(self):
        with TemporaryDirectory() as folder, patch.object(a, "DPDK", Path(folder) / "luci.dpdk-control"), \
                patch.object(a, "LEGACY_DPDK", Path(folder) / "luci.dpdk"):
            self.assertIsNone(a.observation_api())
            script = ("#!/usr/bin/python3 -BS\nPPE_WINDOW = '/mock'\n"
                      "service = current_sample = live_load = ppe_window = lambda: __file__\n"
                      "if __name__ == '__main__': raise AssertionError('control invoked')\n")
            a.LEGACY_DPDK.write_text(script)
            self.assertEqual(a.observation_api()["service"](), str(a.LEGACY_DPDK))
            a.LEGACY_DPDK.write_bytes(b"\x7fELF\0")
            self.assertIsNone(a.observation_api())
            a.DPDK.write_text(script)
            self.assertEqual(a.observation_api()["service"](), str(a.DPDK))
            for broken in ("#!/usr/bin/python3\nbad:", "#!/usr/bin/python3\nPPE_WINDOW = 1\n"):
                a.DPDK.write_text(broken)
                self.assertIsNone(a.observation_api())

    def test_cache_and_outages(self):
        with (
            TemporaryDirectory() as d,
            patch.object(a, "CACHE", Path(d) / "cache"),
            patch.object(a, "TRAFFIC", Path(d) / "window"),
            patch.object(a, "boottime", return_value=52000),
            patch.object(a.time, "time", return_value=102),
            patch.object(a, "observe", side_effect=BlockingIOError),
        ):
            a.TRAFFIC.write_text(json.dumps(data()))
            s = a.snapshot({"example": 1})
            a.publish(s)
            self.assertEqual(a.CACHE.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("hardware", s)
            self.assertNotIn("npu_milli", a.cached())
            self.assertEqual(a.cached()["devices"][0]["up"], 35)
            s["traffic"]["remaining"] = 1
            a.publish(s)
            with patch.object(a, "boottime", return_value=52005):
                self.assertNotIn("traffic", a.cached())
                self.assertEqual(a.cached()["devices"], [])
            with patch.object(a, "boottime", return_value=83000):
                self.assertFalse(a.cached())
            a.TRAFFIC.write_text("not json")
            self.assertNotIn("traffic", a.snapshot(None))
            a.CACHE.write_text("[]")
            self.assertFalse(a.cached())

    def test_disabled_and_toggle(self):
        rpc = runpy.run_path(str(RPC))
        main = rpc["configure"].__globals__
        calls = []
        with patch.dict(
            main,
            ubus=lambda *args: {"values": {}},
            locked=lambda **kw: nullcontext(),
            run=lambda argv: calls.append(argv) or b"",
            check=lambda *_: None,
            expand_inform=lambda url: url,
        ):
            cfg = rpc["settings"]()
            self.assertFalse(cfg["npu_assist"])
            with patch.object(a, "cached", side_effect=AssertionError):
                self.assertEqual(rpc["assist"](), {"enabled": False})
            args = {
                "previous": json.dumps(cfg),
                "settings": json.dumps(dict(cfg, npu_assist=True)),
            }
            self.assertTrue(rpc["configure"](args)["saved"])
            self.assertEqual(
                [i for i in calls if i[0].startswith("/etc/init.d")],
                [[rpc["ASSIST"], "enable"], [rpc["ASSIST"], "reload"]],
            )
            self.assertNotIn("wireless", str(calls))
            calls.clear()
            with patch.dict(main, ubus=lambda *args: {"values": {"npu_assist": "1"}}):
                self.assertTrue(
                    rpc["configure"](
                        {"previous": args["settings"], "settings": args["previous"]}
                    )["saved"]
                )
                self.assertIn("delete", str(calls))
                self.assertNotIn(rpc["INIT"], str(calls))
