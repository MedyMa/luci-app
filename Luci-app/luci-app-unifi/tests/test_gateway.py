"""Gateway safety and the rpcd rollback handshake. No credentials or devices."""

import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import luci_gateway as g


class DefaultTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        folder = self.stack.enter_context(TemporaryDirectory())
        self.stack.enter_context(patch.object(g, "PENDING", Path(folder, "pending")))
        self.stack.enter_context(patch.object(g, "locked", return_value=nullcontext()))
        self.stack.enter_context(patch.object(g, "run", return_value=b""))
        self.stack.enter_context(patch.object(g.wifi, "progress", return_value={}))
        self.stack.enter_context(patch.object(g.wifi, "revision", return_value="r"))
        self.pairs = dict(
            zip(
                ("default_MT7990_1_1", "default_MT7990_1_2", "default_MT7990_2"),
                ("ra0", "rai0", "rax0"),
                strict=True,
            )
        )
        self.cfg = {"management_network": "wan"}
        self.rows = {k: {".type": "wifi-iface", "mode": "ap", "network": "lan"} for k in self.pairs}
        self.aps = [{"ifname": d, "bridge": "br-lan", "direct": False} for d in self.pairs.values()]
        self.topo = {
            "network": "wan",
            "gateway": "192.168.1.1",
            "bridge": "br-wan",
            "issue": None,
            "aps": self.aps,
        }
        self.stack.enter_context(patch.object(g.wifi, "config_rows", return_value=self.rows))
        self.stack.enter_context(patch.object(g.wifi, "topology", return_value=self.topo))
        self.stack.enter_context(patch.object(g.wifi, "ubus", side_effect=self.bus))
        self.ops = []

    def bus(self, obj, action, args=None):
        if obj == "network.wireless":
            return {
                "radio": {"interfaces": [{"ifname": v, "section": k} for k, v in self.pairs.items()]}
            }
        if obj == "uci" and action == "get":
            return {"values": self.cfg}
        self.ops.append((obj, action, args))
        if obj == "session" and action == "create":
            return {"ubus_rpc_session": "test"}
        return {}

    def switched(self):
        for row in self.rows.values():
            row.update(network="wan", be14_native="lan")
        for port in self.aps:
            port.update(bridge="br-wan", direct=True)

    def test_opt_in(self):
        self.assertFalse(g.snapshot()[0])
        job = g.change("on", "r")
        self.assertEqual(3, sum(m == "set" for _, m, _ in self.ops))
        self.assertTrue(self.ops[-1][2]["rollback"])
        self.assertEqual(100, self.ops[-1][2]["timeout"])
        self.assertNotIn("session", job)
        self.assertEqual(g.change("confirm", "bad"), {"error": "expired"})
        self.assertEqual(g.change("confirm", job["token"]), {"error": "wait"})
        self.switched()
        self.assertEqual(g.change("confirm", job["token"]), {"saved": True})
        undo = g.change("off", "r")
        self.assertEqual(3, sum(m == "delete" for _, m, _ in self.ops))
        self.assertTrue(g.change("revert", undo["token"])["saved"])
        self.assertIn("rollback", [m for _, m, _ in self.ops])

    def test_refuse_drift(self):
        self.assertIn("error", g.change("on", "stale"))
        self.assertIn("error", g.change("other", "r"))
        self.assertIn("error", g.change("off", "r"))
        self.cfg["auto_provision"] = "1"
        self.assertIn("error", g.change("on", "r"))
        self.cfg.pop("auto_provision")
        self.aps[0]["bridge"] = "br-wan"
        self.assertIn("error", g.change("on", "r"))
        self.switched()
        self.rows["default_MT7990_1_2"].pop("be14_native")
        self.assertIn("error", g.change("off", "r"))
        self.assertFalse(self.ops)

    def test_expiry(self):
        job = g.change("on", "r")
        with patch.object(g.time, "monotonic", return_value=1e12):
            self.assertIn("error", g.change("confirm", job["token"]))
        self.assertNotIn("confirm", [m for _, m, _ in self.ops])
