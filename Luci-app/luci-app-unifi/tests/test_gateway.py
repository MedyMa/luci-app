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
                "radio": {
                    "interfaces": [{"ifname": v, "section": k} for k, v in self.pairs.items()]
                }
            }
        if obj == "uci" and action == "get":
            return {"values": self.cfg}
        self.ops.append((obj, action, args))
        if obj == "session" and action == "create":
            return {"ubus_rpc_session": "test"}
        return {}

    def switched(self):
        for row in self.rows.values():
            row.update(network="wan", be14_native="lan", be14_native_trial="lan")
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
        for row in self.rows.values():
            row.pop(g.TRIAL)
        undo = g.change("off", "r")
        self.assertEqual(3, sum(m == "delete" for _, m, _ in self.ops))
        self.assertTrue(g.change("revert", undo["token"])["saved"])
        self.assertIn("rollback", [m for _, m, _ in self.ops])

    def test_local_only_even_after_configuration_restore(self):
        row = next(iter(self.rows.values()))
        for field in ("be14_ucg_managed", "be14_ucg_mlo", "be14_ucg_scheduled"):
            with self.subTest(field=field):
                row[field] = "1"
                self.assertFalse(g.describe()["available"])
                self.assertIn("error", g.change("on", "r"))
                self.assertFalse(self.ops)
                del row[field]
        job = g.change("on", "r")
        self.switched()
        row["be14_ucg_managed"] = "1"
        self.assertEqual(g.change("confirm", job["token"]), {"error": "wait"})
        del row["be14_ucg_managed"]
        self.rows["extra"] = {g.TRIAL: "lan"}
        self.assertEqual(g.change("confirm", job["token"]), {"error": "wait"})
        self.assertNotIn("confirm", [op for _, op, _ in self.ops])
        self.assertTrue(g.change("revert", job["token"])["saved"])

    def test_countdown_excludes_probe_and_accounts_for_slow_apply(self):
        now = 1000

        def probe():
            nonlocal now
            now += 5
            return dict(connected=True, sample=dict(index=1, v4_proxy=0, v4_response=0))

        def bus(obj, action, args=None):
            nonlocal now
            if action == "apply":
                self.assertEqual(g.pending()["expires"], now + g.TIMEOUT)
                now += 3
            return self.bus(obj, action, args)

        with (
            patch.object(g, "probe", side_effect=probe),
            patch.object(g.time, "monotonic", side_effect=lambda: now),
            patch.object(g.wifi, "ubus", side_effect=bus),
        ):
            job = g.change("on-protected", "r")
            self.assertEqual(job["remaining"], g.TIMEOUT - 3)
            self.assertEqual(g.PENDING.stat().st_mode & 0o777, 0o600)
            self.assertTrue(g.change("revert", job["token"])["saved"])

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

    def test_modified_trial_cannot_be_confirmed(self):
        job = g.change("on", "r")
        self.switched()
        next(iter(self.rows.values())).pop(g.TRIAL)
        self.assertEqual(g.change("confirm", job["token"]), {"error": "wait"})
        self.assertNotIn("confirm", [method for _, method, _ in self.ops])
        self.assertTrue(g.change("revert", job["token"])["saved"])
        self.assertEqual(g.change("off", "r"), {"error": "conflict"})

    def test_expiry(self):
        job = g.change("on", "r")
        with patch.object(g.time, "monotonic", return_value=1e12):
            self.assertIn("error", g.change("confirm", job["token"]))
        self.assertNotIn("confirm", [m for _, m, _ in self.ops])

    def test_dual_pair_and_pending_switch(self):
        with patch.object(g, "run", return_value=b'{"saved":true}') as invoke:
            self.assertTrue(g.change("pair-dual", "example")["saved"])
            invoke.assert_called_once_with([g.GATEWAY, "pair-dual"], input=b"example")
            with patch.object(g, "pending", return_value={"target": True}):
                self.assertEqual(g.change("pair-dual", "example"), {"error": "busy"})
            self.assertEqual(invoke.call_count, 1)

    def test_hardware_unavailable_does_not_hide_pairing(self):
        with (
            patch.object(g, "GATEWAY", __file__),
            patch.object(g, "run", side_effect=[OSError(), b'{"paired": true, "ipv6": true}']),
        ):
            status = g.describe()
        self.assertNotIn("hardware", status)
        self.assertTrue(status["vpn_state"]["ipv6"])

    def test_protected_switch(self):
        start = dict(index=7, v4_proxy=30, v4_response=28, v6_proxy=0, v6_response=0)
        with patch.object(g, "probe", return_value={"error": "inactive"}) as check:
            self.assertEqual(g.change("on-protected", "r"), {"error": "return_unavailable"})
            self.assertFalse(self.ops)
            check.return_value = dict(connected=True, sample=start)
            job = g.change("on-protected", "r")
            self.switched()
            for extra in [
                {},
                {"v4_proxy": 31},
                {"v4_proxy": 31, "v6_response": 1},
                {"index": 9, "v4_proxy": 32, "v4_response": 31},
            ]:
                check.return_value = dict(connected=True, sample=dict(start, **extra))
                self.assertEqual(g.change("confirm", job["token"]), {"error": "return_unverified"})
            self.assertNotIn("confirm", [op for _, op, _ in self.ops])
            check.return_value = dict(connected=True, sample=dict(start, v6_proxy=1, v6_response=1))
            self.assertEqual(g.change("confirm", job["token"]), {"saved": True})

    def test_protected_rollback_without_tunnel(self):
        with patch.object(
            g,
            "probe",
            return_value=dict(connected=True, sample=dict(index=1, v4_proxy=0, v4_response=0)),
        ) as check:
            job = g.change("on-protected", "r")
            check.return_value = {"error": "inactive"}
            self.assertEqual(g.change("revert", job["token"]), {"saved": True})

    def test_probe_schema(self):
        for bad in (b"{}", b'{"sample":{"index":2},"connected":true}', b"null", b"not-json"):
            with patch.object(g, "run", return_value=bad):
                self.assertEqual(g.change("probe", ""), {"error": "return_unavailable"})
