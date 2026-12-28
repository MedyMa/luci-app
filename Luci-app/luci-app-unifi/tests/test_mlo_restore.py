"""Exercise the matching vendor package with synthetic UCI and driver snapshots."""

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import wlan


def pair():
    snap = dict(automatic=True, wlan_id="42", provision_network="vlan_ap", mlo_busy=False,
                bindings={band: dict(device="dev_" + band, section="be14_ucg_auto_" + band, eligible=True,
                                     mlo_capable=True, missing=True) for band in ("na", "6e")})
    rows = [dict(id="42", radio=b, essid="Example", security="owe", mld="mld1") for b in snap["bindings"]]
    changes, expected = wlan.plan(rows, snap, "42")
    for band, binding in snap["bindings"].items():
        settings = changes[band]["after"]
        binding.update(deepcopy(settings), missing=False, managed_secondary=True, bridge_attached=True,
                       profile_group="1", observed="Example", applied=deepcopy(settings))
    pending = dict(changes=changes, expected=expected, version="v2", wlan_id="42", network="vlan_ap",
                   automatic=True, policy_fields=True, group_fields=True, started_boot="previous")
    return snap, dict(pending=pending, cfgversion="v1", applied_binding=["old"]), rows


class MloRestore(TestCase):
    def resume(self, state, snap):
        def read(op, **kwargs):
            self.assertEqual(op, "snapshot", "a restored revision must not write wireless")
            return snap

        reload_wireless = Mock()
        with patch.object(agent, "BOOT_ID") as boot, patch.object(agent, "save") as save:
            boot.read_text.return_value = "current"
            agent.finish_pending(state, read=read, reload=reload_wireless, wait=self.fail)
            save.assert_called()
        reload_wireless.assert_not_called()

    def test_committed_pair_confirms_without_another_reload(self):
        snap, state, _ = pair()
        self.resume(state, snap)
        self.assertNotIn("pending", state)
        self.assertEqual(state["cfgversion"], "v2")
        self.assertEqual(state["mlo_status"], "configured")
        self.assertTrue(wlan.mlo_matches(snap, state, live=True))
        for change in (dict(network="lan"), dict(mldgroup="0"), dict(be14_ucg_mlo="99"),
                       dict(managed_secondary=False), dict(macfilter="deny"), dict(disabled="1")):
            with self.subTest(change=change):
                altered = deepcopy(snap)
                altered["bindings"]["na"].update(change)
                self.assertFalse(wlan.mlo_matches(altered, state))
        for change in (dict(profile_group="0"), dict(applied={}), dict(bridge_attached=False)):
            with self.subTest(change=change):
                altered = deepcopy(snap)
                altered["bindings"]["na"].update(change)
                self.assertTrue(wlan.mlo_matches(altered, state))
                self.assertFalse(wlan.mlo_matches(altered, state, live=True))

    def test_dfs_wait_after_upgrade_does_not_acknowledge_or_reload(self):
        snap, state, _ = pair()
        snap["bindings"]["na"]["observed"] = None
        self.resume(state, snap)
        self.assertEqual(state["pending"]["mlo_boot"], "current")
        self.assertEqual(state["cfgversion"], "v1")

    def test_precommit_removal_is_not_replayed(self):
        snap, state, rows = pair()
        for row in rows:
            del row["mld"]
        changes, expected = wlan.plan(rows, snap, "42")
        self.assertEqual(len(changes), 2)
        state["pending"].update(changes=changes, expected=expected)
        self.resume(state, snap)
        self.assertNotIn("pending", state)
        self.assertNotIn("applied_binding", state)
        self.assertEqual(state["cfgversion"], "v1")

    def test_restore_detects_unjournaled_edit_on_either_link(self):
        for band in ("6e", "na"):
            with self.subTest(band=band):
                snap, state, _ = pair()
                del state["pending"]["changes"]["na"]
                snap["bindings"][band]["macfilter"] = "allow"
                self.resume(state, snap)
                self.assertNotIn("pending", state)
                self.assertNotIn("applied_binding", state)

    def test_rollback_detaches_an_unchanged_orphan_in_the_same_commit(self):
        snap, state, _ = pair()
        pending = state["pending"]
        pending.update(rollback=True, started_boot="current")
        del pending["changes"]["na"]
        original = deepcopy(pending["expected"]["na"]["settings"])
        writes, reload_wireless = [], Mock()

        def read(op, **kwargs):
            if op == "snapshot":
                return snap
            self.assertEqual(op, "replace")
            writes.append(kwargs)

        with patch.object(agent, "BOOT_ID") as boot, patch.object(agent, "save"):
            boot.read_text.return_value = "current"
            agent.finish_pending(state, read=read, reload=reload_wireless, wait=self.fail)
        self.assertEqual(len(writes), 1)
        self.assertTrue(writes[0]["rollback"])
        self.assertFalse(writes[0]["mlo_peers"])
        self.assertTrue(writes[0]["changes"]["6e"]["remove"])
        peer = writes[0]["changes"]["na"]
        self.assertEqual(peer["before"], original)
        del original["be14_ucg_mlo"]
        self.assertEqual(peer["after"], dict(original, mldgroup="0"))
        reload_wireless.assert_called_once()
        self.assertNotIn("pending", state)

    def test_schedules_in_different_timezones_stay_independent(self):
        snap, _, rows = pair()
        for row, zone in zip(rows, ("UTC", "Asia/Shanghai")):
            row.update(schedule_enabled=True, schedule=["mon|1000-1100"], timezone=zone)
        with patch.object(wlan.schedule, "site_minute", return_value=605):
            changes, expected = wlan.plan(rows, snap, "42", allow_withdraw=True)
        self.assertEqual({t["mlo_status"] for t in expected.values()}, {"policy"})
        self.assertEqual([c["after"]["mldgroup"] for c in changes.values()], ["0", "0"])
