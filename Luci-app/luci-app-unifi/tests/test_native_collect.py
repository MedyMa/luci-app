"""Exercise packed BE14 responses on a Linux build host without touching WEXT."""
from ctypes import c_char_p, c_int, c_uint
from ipaddress import IPv6Address
from pathlib import Path
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import agent
import luci_retries
import luci_signal
import mlo_identity as identity
import native_collect as native
import radio_stats as radio
import telemetry
import system_stats

AP = bytes.fromhex("02000000ffaa")
A = bytes.fromhex("020000000001")
B = bytes.fromhex("020000000002")
OWNER = bytes.fromhex("020000000003")
V6 = IPv6Address("2001:db8::a").packed
PORT = ("rai0", AP.hex(":"), "Office", "na")


def table(version, *rows, cookie=37):
    return identity._HEADER.pack(f"BML{version}".encode(), cookie) + b"".join(rows)


def peer(link=A, *, generation=31, owner=OWNER, role=2, setup=1, ticket=24, links=2, mask=5):
    return AP, link, owner, role, generation, ticket, setup, links, mask, 2**60, 0, 0, 0, 7


class NativeCollect(TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        source = Path(native.__file__).resolve().parents[1] / "src/be14_collect.c"
        # The standalone LuCI build pins r102. Only that release lacks BWP2/BMLA.
        cls.legacy = "PKG_RELEASE:=102" in (source.parents[1] / "Makefile").read_text().splitlines()
        lib = Path(tmp.name) / "fixture.so"
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-std=gnu11", "-O2", "-shared", "-fPIC",
                        "-Wl,--wrap=open,--wrap=ioctl,--wrap=fopen",
                        "-Wl,--wrap=socket,--wrap=sendto,--wrap=recvmsg,--wrap=poll", str(source),
                        str(Path(__file__).with_name("collect_fixture.c")), "-o", str(lib)], check=True)
        cls.lib = native._load(lib)
        cls.lib.feed.argtypes = [c_int, c_char_p, c_uint]
        cls.lib.reset.restype = None

    def setUp(self):
        swap = patch.object(native, "library", self.lib)
        swap.start()
        self.addCleanup(swap.stop)
        self.addCleanup(self.lib.reset)

    def feed(self, flag, data):
        self.assertEqual(self.lib.feed(flag, data, len(data)), 0)

    def test_radio_policy_is_read_only_and_scoped(self):
        def read(data):
            self.lib.reset()
            self.feed(0x4d3e, data)
            return native.radio_policy("rax0")

        def wire(*, ap=AP, phase=3, device=1, expiry=123, code=0, limits=b""):
            return struct.pack("<4s6s6BHI92s", b"BWP1", ap, 37, 2, 1, 1,
                               device, phase, code, expiry, limits)

        with patch.object(Path, "read_text", return_value=AP.hex(":")):
            self.assertIsNone(native.radio_policy("rax0"))
            self.assertIsNone(read(wire(ap=A)))
            self.assertIsNone(read(wire()[:-1]))
            self.assertIsNone(read(wire(phase=4)))
            self.assertIsNone(read(wire(phase=2, limits=b"xy")))
            self.assertIsNone(read(wire(code=2, limits=b"xy")))
            self.assertEqual(read(wire(phase=2))["afc_state"], "hold")
            for data in (wire(), wire(expiry=0), wire(limits=bytes([5, 127])),
                         wire(limits=bytes([80, 55]))):
                self.assertEqual(read(data)["table_state"], "invalid")
            info = read(wire(device=2, limits=bytes([8, 48]) + bytes(56) + bytes([18, 40])))
            self.assertEqual(info["he_power_mode"], "LPI+SP")
            self.assertEqual(info["eml_config"], "emlmr")
            self.assertIsNone(info["emlmr_operational"])
            self.assertFalse(info["auto_sp"] or info["grant_verified"])
            self.assertEqual(info["limits_20mhz"], [
                dict(center_mhz=5955, limit_dbm=17), dict(center_mhz=6535, limit_dbm=20)])
            basic = struct.pack("<4s6s3B101x", b"BWP1", AP, 37, 1, 1)
            self.assertEqual(read(basic)["afc_state"], "not_built")
            self.assertNotIn("afc_state", read(struct.pack("<4s6s3B101x", b"BWP1", AP, 40, 1, 0)))
            self.assertIsNone(native.radio_policy("../rax0"))
            self.assertEqual(self.lib.calls(0x4d3e), 1)

    def test_firmware_date_and_stop_ack_are_not_authority(self):
        def read(wm=b"20261209", stop=2, control=0, epoch=37):
            self.lib.reset()
            self.feed(0x4d3e, b"legacy")
            self.feed(0x4d3f, struct.pack("<4s6s6B98x8s8sBBQ", b"BWP2", AP,
                      37, 0, 1, 1, 0, 2, wm, b"20260721", stop, control, epoch))
            return native.radio_policy("rax0")

        with patch.object(Path, "read_text", return_value=AP.hex(":")):
            info = read()
            if self.legacy:
                self.assertIsNone(info)
                self.assertEqual(self.lib.calls(0x4d3e), 1)
                self.assertEqual(self.lib.calls(0x4d3f), 0)
                return
            self.assertEqual(info["wm_build"], "20261209")
            self.assertEqual(info["wa_build"], "20260721")
            self.assertEqual(info["driver_epoch"], 37)
            self.assertEqual(info["afc_stop"], "command_ack")
            self.assertFalse(info["firmware_lease"] or info["auto_sp"] or info["emlmr_control"])
            self.assertIsNone(info["emlmr_operational"])
            self.assertEqual(read(stop=1)["afc_stop"], "pending")
            self.assertIsNone(read(wm=b"")["wm_build"])
            self.assertIsNone(read(wm=b"garbage"))
            self.assertIsNone(read(stop=3))
            self.assertIsNone(read(control=1))
            self.assertIsNone(read(epoch=0))
            self.assertEqual(self.lib.calls(0x4d3e), 0)

    def test_read_only_mr_snapshot_is_not_mode_confirmation(self):
        def read(mask, reserved=0, flags=3):
            self.lib.reset()
            self.feed(0x4d3d, b"legacy")
            self.feed(0x4d3f, b"supported")
            peer = struct.pack("<6s6s6sBQQBBBBHHHBBBBB", AP, A, OWNER, 2, 31, 24,
                               1, 2, 2, flags, 5, 5, 1, 0xf0, 0x0f, 2, mask, reserved)
            ordinary = struct.pack("<6s6s6sBQQ15x", AP, B, B, 1, 32, 0)
            self.feed(0x4d40, struct.pack("<4sQ", b"BMLA", 37) + ordinary + peer)
            return native.link_details("rai0")

        with patch.object(Path, "read_text", return_value=AP.hex(":")):
            if self.legacy:
                self.assertEqual(read(5), [])
                self.assertEqual(self.lib.calls(0x4d3d), 1)
                self.assertEqual(self.lib.calls(0x4d40), 0)
                return
            row, = read(5)
            self.assertEqual(row["emlmr_delay_code"], 2)
            self.assertEqual(row["emlmr_wtbl_band_mask"], 5)
            self.assertIsNone(row["emlmr_operational"])
            self.assertFalse(row["emlmr_control"])
            self.assertIsNone(read(255)[0]["emlmr_wtbl_band_mask"])
            self.assertEqual(read(0)[0]["emlmr_wtbl_band_mask"], 0)
            self.assertEqual(read(8), [])
            self.assertEqual(read(1, reserved=1), [])
            self.assertEqual(read(1, flags=1), [])
            self.assertEqual(self.lib.calls(0x4d3d), 0)

    def test_link_details_are_opt_in_and_preserve_protocol_ids(self):
        peer_row = struct.pack("<6s6s6sBQQBBBBHHHBB", AP, A, OWNER, 2, 31, 24,
                               1, 2, 2, 13, 5, 5, 1, 0xf0, 0x0f)
        ordinary = struct.pack("<6s6s6sBQQ12x", AP, B, B, 1, 32, 0)
        self.feed(0x4d35, table(4))
        with patch.object(Path, "read_text", return_value=AP.hex(":") + "\n"):
            self.assertEqual(native.link_details("rai0"), [])
            self.feed(0x4d3d, table(9, ordinary, peer_row))
            self.assertEqual(native.link_details("../rai0"), [])
            self.assertEqual(native.link_details("rai0"), [dict(
                bssid=AP.hex(":"), link_mac=A.hex(":"), mld_mac=OWNER.hex(":"),
                generation=31, ticket=24, cookie=37, setup=True, link_id=2,
                valid_links=5, active_links=5, nstr_bitmap=1,
                tid_map_dl=0xf0, tid_map_ul=0x0f, emlsr_capable=True,
                emlmr_capable=False, epcs_capable=True, mscs_capable=True)])
        self.assertEqual(self.lib.calls(0x4d35), 0)
        self.assertEqual(self.lib.calls(0x4d3d), 1)
        with patch.object(native, "library", object()):
            self.assertEqual(native.link_details("rai0"), [])

    def test_link_details_reject_inconsistent_evidence(self):
        def row(ap=AP, link=A, link_id=0, valid=3, active=3, nstr=2, caps=2, ticket=24):
            return struct.pack("<6s6s6sBQQBBBBHHHBB", ap, link, OWNER, 2, 31, ticket,
                               0, 2, link_id, caps, valid, active, nstr, 255, 255)

        with patch.object(Path, "read_text", return_value=AP.hex(":")):
            for bad in (table(4, row()), table(9, row(), cookie=0), table(9, row()[:-1]),
                        table(9, row(), row()), table(9, row(), row(link=B)),
                        *(table(9, item) for item in (
                            row(ap=B), row(link_id=16), row(link_id=2), row(valid=1),
                            row(active=7), row(active=2), row(nstr=1), row(nstr=4),
                            row(ticket=0), row(caps=16)))):
                with self.subTest(wire=bad.hex()):
                    self.lib.reset()
                    self.feed(0x4d3d, bad)
                    self.assertEqual(native.link_details("rai0"), [])
                    self.assertEqual(self.lib.calls(0x4d3d), 1)

    def test_activity_and_mlo_match_python_with_ack_and_retry_resets(self):
        def collect(library):
            activity = agent.LocalActivity()
            state = dict(key="ab" * 16, adopted_mac="ap")
            history = []
            base = 2**60
            with patch.object(native, "library", library):
                for tick in range(5):
                    snap = dict(_be14_sampled=tick * 1.5, _be14_lan={("main", "ap")})
                    payload = dict(default=False, mac="ap")
                    groups = []
                    stations = []
                    for owner, count in (("mld", 2), ("ordinary", 1)):
                        links = []
                        for index in range(count):
                            vap = dict(radio="na", channel=40, bw=80)
                            if owner == "ordinary" and tick == 4:
                                vap["channel"] = 44
                            sta = dict(**vap, is_mlo=count == 2, rx_bytes=base + tick**2,
                                       tx_bytes=base + 2*tick, wifi_tx_attempts=40*tick, tx_retries=20*tick)
                            old = max(0, tick - 1)
                            first = dict(rx_bytes=base + old**2, tx_bytes=base + 2*old)
                            if tick == 3 and index:
                                first["rx_bytes"] -= 1
                            mpdu = (40*old, 20*old - int(tick == 2 and index == 1))
                            links.append(agent.ActivityLink((), count, sta, vap, first, mpdu, True, False))
                            stations.append(sta)
                        groups.append((("scope", owner), links, True))
                    with patch.object(activity, "sessions", return_value=groups):
                        activity.previous = activity.prepare(payload, snap, state)
                    history.append((stations, snap, activity.previous))
            return history

        expected = collect(None)
        with patch.object(agent, "activity_window", side_effect=AssertionError), \
                patch.object(self.lib, "be14_activity_batch", wraps=self.lib.be14_activity_batch) as batch:
            actual = collect(self.lib)
        self.assertEqual(batch.call_count, 4)
        self.assertEqual(actual, expected)
        stations, snap, _ = actual[2]
        self.assertNotIn("tx_retries_mov", stations[0])
        self.assertEqual(stations[2]["tx_retries_mov"], 20)
        mlo = snap["_be14_sessions"]["scope", "mld"]
        self.assertEqual((mlo["up"], mlo["down"], mlo["up_bytes"]), (4, 2, 2**61 + 8))
        single = snap["_be14_sessions"]["scope", "ordinary"]
        self.assertEqual((single["up"], single["raw_up"], single["interval_ms"]), (1, 2, 3000))
        self.assertNotIn("throughput", actual[3][0][0])
        self.assertIn("throughput", actual[3][0][2])
        self.assertNotIn("tx_retries_mov", actual[4][0][2])

    def test_activity_limits_and_wide_lifetime_sum(self):
        base = 2**63
        sta = dict(rx_bytes=base, tx_bytes=1)
        link = agent.ActivityLink((), 1, sta, {}, sta, None, True, False)
        prior = agent.ActivitySample(0, ((base, 0),), [], None, {})
        groups = [(None, [link], True, prior)]
        for dt, valid in ((0.24, False), (0.25, True), (75, True), (75.01, False)):
            buf = native.activity_batch(groups, dt)
            self.assertIsNotNone(buf)
            self.assertEqual(bool(native.activity_result(buf, 0, 1)), valid)
        with patch.object(native, "create_string_buffer", side_effect=MemoryError):
            self.assertIsNone(native.activity_batch(groups, 1))
            self.assertIsNone(native.radio_totals([sta], [{}]))
        reset = link._replace(first=dict(rx_bytes=base + 1, tx_bytes=1))
        buf = native.activity_batch([(None, [reset], True, prior)], 1)
        self.assertIsNotNone(buf)
        self.assertIsNone(native.activity_result(buf, 0, 1))
        self.assertIsNone(agent.activity_window(prior, [reset], ((base, 1),), 1))
        mld = [(None, [link, link], True, prior._replace(values=prior.values * 2))]
        self.assertIsNone(native.activity_batch(mld, 1))
        self.assertEqual(agent.activity_window(mld[0][3], mld[0][1], ((base, 1),) * 2, 1)[1][0], 2**64)
        sta.update(rx_bytes=1, tx_bytes=2**30)
        small = prior._replace(values=((0, 0),) * 2)
        buf = native.activity_batch([(None, [link, link], True, small)], 1)
        self.assertIsNotNone(buf)
        self.assertIsNone(native.activity_result(buf, 0, 2))
        self.assertEqual(self.lib.be14_activity_batch(buf, len(buf) - 1), -1)

    def test_radio_totals_use_disjoint_mpdus_and_independent_packet_mask(self):
        rows = [dict(wifi_tx_attempts_mov=2, tx_retries_mov=1),
                dict(wifi_tx_attempts_mov=70, tx_retries_mov=10)]
        samples = [dict(packet_delta=12), {}]
        self.assertEqual(native.radio_totals(rows, samples), dict(tx_retries=11, tx_retries_pct=13.25))
        samples[1]["packet_delta"] = 15
        rows[0].pop("tx_retries_mov")
        self.assertEqual(native.radio_totals(rows, samples), dict(tx_packets=27))
        rows[0]["tx_retries_mov"] = 0x7fffffff
        self.assertEqual(native.radio_totals(rows, samples), dict(tx_packets=27))
        rows = [dict(wifi_tx_attempts_mov=0, tx_retries_mov=0)] * 2
        self.assertEqual(native.radio_totals(rows, samples), dict(tx_packets=27))

    def census(self, view=identity._controller_roles):
        with patch.object(identity, "runtime_abi", return_value=2), \
                patch.object(socket, "if_nametoindex", return_value=10):
            return identity._census([PORT], query=view, scopes=lambda _: {"rai0": ("office-AP", 73)})

    def test_independent_mpdu_and_dual_observations_match_by_link(self):
        self.feed(0x4d33, table(3))
        self.feed(0x4d38, table(6, identity._MPDU_PEER.pack(*peer(mask=13), 12),
                                identity._MPDU_PEER.pack(*peer(B, setup=0, mask=13), 14)))
        addr = (b"\xc0\x00\x02\x0a", 1, 10, 50, V6, 1, 10, 50)
        conflict = (bytes(4), 255, 0, 0, bytes(16), 0, 0, 0)
        self.feed(0x4d3b, table(8, identity._DUAL_PEER.pack(*peer(B, setup=0), *conflict),
                                identity._DUAL_PEER.pack(*peer(), *addr)))
        idx, scope, cookie, rows = self.census()[PORT]
        self.assertEqual((idx, scope, cookie), (10, ("office-AP", 73), 37))
        a, b = A.hex(":"), B.hex(":")
        self.assertEqual(rows[a], (2, OWNER.hex(":"), 31, 24))
        self.assertEqual(rows.setup, {a})
        self.assertEqual(rows.link_counts, {a: 2, b: 2})
        self.assertEqual(rows.metrics[a], dict(rx_bytes=2**60, tx_bytes=0, tx_retries=7))
        self.assertEqual(rows.tx_mpdus, {a: 12, b: 14})
        self.assertEqual(rows.uplink[a], ("192.0.2.10", 10, 50, 1))
        self.assertIs(rows.uplink[b], False)
        self.assertEqual(rows.uplink6[a], ("2001:db8::a", 10, 50, 1))
        self.assertEqual([self.lib.calls(i) for i in (0x4d33, 0x4d38, 0x4d3b)], [0, 1, 1])
        self.census()
        self.assertEqual(self.lib.calls(0x4d38), 2)

    def test_optional_mismatch_never_replaces_primary(self):
        for kw, cookie in ((dict(), 44), (dict(generation=32), 37), (dict(setup=0), 37),
                           (dict(ticket=25), 37), (dict(links=1), 37)):
            with self.subTest(kw=kw, cookie=cookie):
                self.lib.reset()
                self.feed(0x4d33, table(3))
                self.feed(0x4d38, table(6, identity._MPDU_PEER.pack(*peer(mask=13), 17)))
                extra = identity._UPLINK_PEER.pack(*peer(**kw), b"\xc0\x00\x02\x09", 2, 10, 50)
                self.feed(0x4d35, table(4, extra, cookie=cookie))
                rows = self.census()[PORT][3]
                self.assertFalse(rows.has_uplink)
                self.assertFalse(rows.uplink)
                self.assertEqual(rows.tx_mpdus, {A.hex(":"): 17})

    def test_invalid_identity_never_reaches_a_second_reader(self):
        valid = identity._STATS_PEER.pack(*peer())
        for bad in (table(3, valid, valid), table(3, valid[:-1]), table(3, valid, cookie=0),
                    table(3, B + valid[6:]), table(3, identity._STATS_PEER.pack(*peer(mask=7))),
                    table(3, identity._STATS_PEER.pack(*peer(ticket=0))),
                    table(3, identity._STATS_PEER.pack(*peer(mask=1)))):
            self.lib.reset()
            self.feed(0x4d33, bad)
            with patch.object(identity, "_live_roles", side_effect=AssertionError):
                self.assertEqual(self.census(), {})
            self.assertEqual(self.lib.calls(0x4d33), 1)

    def test_empty_legacy_maximum_and_interface_rollover(self):
        self.feed(0x4d32, table(2))
        self.assertEqual(self.census()[PORT][3], {})
        self.lib.reset()
        self.feed(0x4d32, table(2, *(identity._PEER.pack(AP, b"\x02\x01" + i.to_bytes(4, "big"),
                                                       bytes(6), 0, 0, 0) for i in range(544))))
        self.assertEqual(len(self.census()[PORT][3]), 544)
        with patch.object(identity, "runtime_abi", return_value=2), \
                patch.object(socket, "if_nametoindex", side_effect=[10, 11]):
            self.assertEqual(identity._census([PORT], scopes=lambda _: {}), {})

    def test_single_link_ipv6_and_invalid_age(self):
        ordinary = peer(role=1, links=1, setup=0, owner=A, ticket=0)
        for age, ok in ((119, True), (120, False)):
            self.lib.reset()
            self.feed(0x4d33, table(3, identity._STATS_PEER.pack(*ordinary)))
            row = identity._DUAL_PEER.pack(*ordinary, bytes(4), 0, 0, 0, V6, age, 10, 50)
            self.feed(0x4d3b, table(8, row))
            records = self.census(identity._display_roles)[PORT][3]
            self.assertEqual(bool(records.uplink6), ok)
            self.assertEqual(self.lib.calls(0x4d33), int(not ok))

    def test_vap_and_uplink_share_one_table_with_exact_64bit_values(self):
        line = b" 18446744073709551615 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15\n"
        self.feed(0, b"rai0:" + line + b"eth2:" + line + b"bad:" + line.replace(b" 8 ", b" -1 "))
        snapshot = telemetry.interface_snapshot()
        for name in ("rai0", "eth2"):
            row = telemetry.interface_counters({name}, snapshot)[name]
            self.assertEqual((row["rx_bytes"], row["rx_multicast"], row["tx_collisions"]),
                             (2**64 - 1, 7, 13))
            self.assertEqual((row["rx_dropped"], row["tx_dropped"]), (3, 11))
        self.assertEqual(native.select_devices(snapshot, {"bad"}), {})
        self.assertEqual(self.lib.calls(0), 1)

    def test_large_device_table_never_reopens_proc(self):
        line = b" 0 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15\n"
        many = b"".join(f"vlan{i}:".encode() + line for i in range(160))
        self.feed(0, many + b"rai0:" + line + b"eth2:" + line)
        with patch.object(telemetry, "_proc_counters", side_effect=AssertionError):
            snapshot = telemetry.interface_snapshot()
            for name in ("rai0", "eth2"):
                self.assertEqual(telemetry.interface_counters({name}, snapshot)[name]["tx_bytes"], 8)
        self.assertEqual(self.lib.calls(0), 1)

    def test_system_counters_and_inform_use_the_same_interval(self):
        self.feed(1, b"cpu  110 0 5 25 5 0 0 0 100 50\ncpu0 100 0 0 0\n")
        self.feed(2, b"MemTotal: 1000 kB\nMemAvailable: 350 kB\nMemFree: 100 kB\n"
                     b"SwapCached: 50 kB\nBuffers: 60 kB\nCached: 90 kB\n")
        session = system_stats.SystemStats()
        session.previous_cpu = (100, 0, 0, 15, 0, 0, 0, 0)
        with patch.object(system_stats, "sensors", return_value={}), \
                patch.object(system_stats, "read_text", return_value="0.1 0.2 0.3"), \
                patch.object(system_stats, "cpu_times", side_effect=AssertionError), \
                patch.object(system_stats, "memory_stats", side_effect=AssertionError):
            report = session.report(53)
            self.assertEqual(report["system-stats"], dict(uptime="53", mem="65.0", cpu="50.0"))
            self.assertEqual(report["sys_stats"]["mem_cached"], 90 * 1024)
            self.assertEqual(report["sys_stats"]["mem_used"], 650 * 1024)
            self.assertEqual(report["sys_stats"]["cpu"], 50.0)
            self.assertEqual(session.previous_cpu, (110, 0, 5, 25, 5, 0, 0, 0))
            self.assertEqual([self.lib.calls(i) for i in (1, 2)], [1, 1])
            self.assertNotIn("cpu", session.report(54)["system-stats"])
            session.previous_cpu = (111, 0, 0, 0, 0, 0, 0, 0)
            self.assertNotIn("cpu", session.report(55)["sys_stats"])

    def test_system_invalid_values_omit_only_bad_fields(self):
        self.feed(1, b"cpu  20 15 -1 30\n")
        self.feed(2, b"MemTotal: 100 kB\nMemAvailable: 101 kB\nCached: 18446744073709551615 kB\n")
        self.assertEqual(native.system((1, 2, 3, 4)), (dict(mem_total=102400), None))

    def test_live_sensors_and_loadavg_match_python(self):
        self.feed(3, b"0.01  2.00 3 1/100 55\n")
        self.assertEqual(native.loadavg(), ["0.01", "2.00", "3"])
        self.lib.reset()
        self.feed(3, b"0.01 2.00 +3 1/100 55\n")
        self.assertEqual(native.loadavg(), [])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"thermal/thermal_zone1": dict(type="cpu-thermal", temp=42500),
                     "thermal/thermal_zone2": dict(type="invalid", temp=151000),
                     "hwmon/hwmon1": dict(name="cpu_thermal", temp1_input=43000, fan1_input=0),
                     "hwmon/hwmon2": dict(name="board", temp1_input=-3210, temp1_label="Radio",
                                          temp2_input="bad", fan2_input=1234, fan2_label="Case")}
            for directory, fields in files.items():
                (root / directory).mkdir(parents=True)
                for name, value in fields.items():
                    (root / directory / name).write_text(f"{value}\n")
            expected = system_stats.sensors(root)
            actual = native.sensors(root)
            with patch.object(native, "sensors", return_value=actual), \
                    patch.object(system_stats, "_sensor_inputs", side_effect=AssertionError):
                self.assertEqual(system_stats.sensors(Path("/sys/class")), expected)
            self.assertEqual(expected["general_temperature"], 42)
            self.assertEqual([f["rpm"] for f in expected["fan_table"]], [0, 1234])
            self.assertEqual(len(expected["temperatures"]), 2)
            (root / "hwmon/hwmon2/temp1_input").unlink()
            self.assertEqual(len(native.sensors(root)), 3)

    @staticmethod
    def attr(key, value=b""):
        return struct.pack("=HH", len(value) + 4, key) + value + bytes(-len(value) % 4)

    @staticmethod
    def message(kind, seq, body, flags=0):
        return struct.pack("=IHHII", 16 + len(body), kind, flags, seq, 0) + body

    def dump(self, *rows, flags=2, done=True):
        self.lib.reset()
        self.feed(4, self.message(16, 1, bytes([1, 1, 0, 0]) + self.attr(1, struct.pack("=H", 42))))
        data = b"".join(self.message(42, 2, row, flags) for row in rows)
        self.feed(5, data + (self.message(3, 2, bytes(4)) if done else b""))

    @patch.object(native, "if_nametoindex", return_value=10)
    @patch.object(radio, "command_output", side_effect=AssertionError)
    def test_idle_dump_is_atomic_and_bound_to_interface(self, *_):
        cmd, _, index, mac, sta, idle = map(self.lib.nl_key, range(6))

        def row(link, ms, dev=10):
            return (bytes([cmd, 1, 0, 0]) + self.attr(index, struct.pack("=I", dev)) + self.attr(mac, link)
                    + self.attr(sta, self.attr(idle, struct.pack("=I", ms))))

        self.dump(row(A, 0), row(B, 2345))
        self.assertEqual(radio.station_idle_times("rai0"), {A.hex(":"): 0, B.hex(":"): 2})
        self.assertEqual(self.lib.calls(5), 1)
        for rows, kwargs in (((row(A, 1),), dict(done=False)), ((row(A, 1),), dict(flags=18)),
                             ((row(A, 1), row(B, 2, 11)), {}), ((row(A, 1), row(A, 2)), {})):
            self.dump(*rows, **kwargs)
            self.assertEqual(radio.station_idle_times("rai0"), {})

    @patch.object(native, "if_nametoindex", return_value=10)
    @patch.object(radio.os.path, "exists", return_value=True)
    @patch.object(radio, "command_output", side_effect=AssertionError)
    def test_current_channel_deltas_reset_and_no_partial_baselines(self, *_):
        _, cmd, index, *unused = map(self.lib.nl_key, range(6))
        survey, freq, used, noise, *times = map(self.lib.nl_key, range(6, 14))
        surveys = radio.RadioSurveys()
        interface = dict(ifname="rai0", frequency=5180, up=True)

        def row(ms, mhz=5180):
            data = (self.attr(freq, struct.pack("=I", mhz)) + self.attr(used)
                    + self.attr(noise, struct.pack("=b", -87))
                    + b"".join(self.attr(k, struct.pack("=Q", v)) for k, v in zip(times, ms)))
            return bytes([cmd, 1, 0, 0]) + self.attr(index, struct.pack("=I", 10)) + self.attr(survey, data)

        def sample(*ms, width=80, done=True):
            self.dump(row(ms, 5600), row(ms), done=done)
            return surveys.sample("na", interface, width)

        self.assertEqual(sample(2**60, 20, 5, 6), dict(noise=-87))
        self.assertEqual(sample(2**60 + 100, 55, 15, 26),
                         dict(noise=-87, cu_total=35, cu_self_tx=10, cu_self_rx=20))
        self.assertEqual(sample(2**60 + 200, 56, 25, 36), dict(noise=-87, cu_total=1))
        self.assertEqual(sample(1, 0, 0, 0), dict(noise=-87))
        self.assertEqual(sample(2, 1, 0, 0, width=40), dict(noise=-87))
        self.assertEqual(sample(3, 1, done=False), {})
        self.assertEqual(sample(4, 1), dict(noise=-87))
        self.assertEqual(sample(5, 1), dict(noise=-87, cu_total=0))

    def test_older_library_retains_iw_reader(self):
        with patch.object(native, "library", object()), \
                patch.object(radio, "command_output", return_value=f"Station {A.hex(':')} (on rai0)\n"
                                                                 "\tinactive time: 2000 ms\n"):
            self.assertEqual(radio.station_idle_times("rai0"), {A.hex(":"): 2})

    def test_one_proc_read_without_native_device_table(self):
        raw = "rai0: " + " ".join(map(str, range(16))) + "\n"
        with patch.object(native, "library", None), \
                patch.object(Path, "read_text", return_value=raw + raw.replace("rai0", "eth2")) as read:
            table = telemetry.interface_snapshot()
            for name in ("rai0", "eth2"):
                self.assertEqual(telemetry.interface_counters({name}, table)[name]["tx_collisions"], 13)
            read.assert_called_once()

    def test_fdb_keeps_conflicting_entries_only_for_candidate_owners(self):
        row = identity._FDB.pack
        data = b"FDB1" + row(10, 11, 73, 5, A) + row(10, 12, 73, 4, B) + row(10, 0, 73, 65535, A)
        with patch.object(socket, "if_indextoname", side_effect={10: "br-lan", 11: "rai0", 12: "ra0"}.__getitem__):
            self.assertEqual(identity._native_ports(data, {A}), {("br-lan", A.hex(":")): [None]})
            self.assertEqual(identity._native_ports(data + row(0, 12, 73, 4, B), {A}), {})

    def test_mpdu_ioctl_failure_can_use_older_stats(self):
        self.feed(0x4d33, table(3, identity._STATS_PEER.pack(*peer())))
        # Advertise the MPDU ABI but reject the ioctl in the driver fixture.
        self.feed(0x4d38, bytes(65535))
        rows = self.census()[PORT][3]
        self.assertEqual(rows.metrics[A.hex(":")]["tx_retries"], 7)
        self.assertFalse(rows.tx_mpdus)
        self.assertEqual(self.lib.calls(0x4d33), 1)

    def test_map_utilization_requires_matching_ap(self):
        ap = dict(name="rai0", bssid=AP.hex(":"))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for value in (0, 1, 127, 128, 255):
                self.lib.reset()
                self.feed(0x099b, AP + bytes([value]) + bytes(12))
                self.assertEqual(radio.map_utilization(sock, ap), round(value * 100 / 255))
                self.assertIsNone(radio.map_utilization(sock, dict(ap, bssid=B.hex(":"))))

    def test_radio_bss_and_mode_match_legacy_layout(self):
        words = list(range(34)) + [-82]
        words[0], words[29] = 2**60, 3
        radio_data = radio._RADIO_COUNTS.pack(*words)
        bss_data = radio._BSS_COUNTS.pack(*range(37))
        self.feed(0x190d, radio_data)
        self.feed(0x1931, bss_data)
        self.feed(0x050c, struct.pack("@L", 1 << 10))
        self.feed(0x1903, b"\x06")
        layouts = {}
        self.assertEqual(telemetry.wext_radio("rai0", "na", layouts), ("EHT", 160))
        self.assertEqual(layouts["na"], "80+80")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for fn, raw in ((radio.radio_counters, radio_data), (radio.bss_counters, bss_data)):
                actual = fn(sock, "rai0")
                with patch.object(native, "library", None), patch.object(radio, "wext_data", return_value=raw):
                    self.assertEqual(actual, fn(sock, "rai0"))

    def test_luci_retry_dedup_and_signal_membership(self):
        a, b = A.hex(":"), B.hex(":")
        data = bytearray(radio._STA_SIZE)
        data[:6] = A
        radio._STA_COUNTS.pack_into(data, radio._STA_HEADER.size, *([0] * 8 + [37, 0]))
        radio._STA_TRAILER.pack_into(data, radio._STA_HEADER.size + radio._STA_COUNTS.size, *([0] * 7 + [1]))
        self.feed(0x1981, bytes(data))
        ap = dict(zip(("name", "bssid", "essid", "radio"), PORT), sta_table=[dict(mac=a)])
        self.assertEqual(luci_retries.station_retries([ap]), {("rai0", a): 37})
        self.assertEqual(luci_retries.station_retries([ap, dict(ap, radio="ng", name="ra0")]), {})
        self.assertEqual(self.lib.calls(0x1981), 1)
        row = radio._SIGNAL_ROW.pack(A, -40, -52, 0, -127, 80)
        self.feed(0x4d37, (struct.pack("<Q", 1) + row).ljust(radio._SIGNAL_CAP, b"\0"))
        self.assertEqual(luci_signal.radio_signals([ap], {PORT: (None, (1, None, 2, {a: ()}))}),
                         {("rai0", a): -40})
        self.assertEqual(luci_signal.radio_signals([dict(ap, sta_table=[dict(mac=b)])],
                                                  {PORT: (None, (1, None, 2, {b: ()}))}), {})
        ap["sta_table"][0]["signal"] = -68
        self.assertEqual(luci_signal.radio_signals([ap], {PORT: (None, (1, None, 2, {a: ()}))}), {})
        self.assertEqual(self.lib.calls(0x4d37), 2)

    def test_airtime_boundaries_and_single_read(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            ws = native.Workspace()
            main = dict(name="rai0", bssid=AP.hex(":"))
            for counts, expected in (
                ((500000, 2500, 5000, 7500), (100, 0, 2, 2)),
                ((12500, 7500, 5000, 2500), (2, 2, 0, 0)),
                ((500001, 1, 1, 500000), (-1, -1, -1, 100)),
                ((200000, 1, 2**64 - 1, 500001), (40, -1, -1, -1)),
            ):
                self.lib.reset()
                self.feed(0x4d3c, radio._SURVEY.pack(b"BRF1", AP, 40, 500, *counts))
                self.assertEqual(radio.passive_bucket(sock, main, 40, ws, True), (500, *expected))
                self.assertEqual(self.lib.calls(0x4d3c), 1)

    def test_survey_rejects_stale_or_different_channel(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            ws = native.Workspace()
            main = dict(name="rai0", bssid=AP.hex(":"))
            for age, ok in ((239, False), (240, True), (1500, True), (1501, False)):
                self.lib.reset()
                values = (age, 10000, 300, 700, 12000)
                self.feed(0x4d3c, radio._SURVEY.pack(b"BRF1", AP, 40, *values))
                self.assertEqual(radio.passive_bucket(sock, main, 40, ws), values if ok else None)
                self.assertIsNone(radio.passive_bucket(sock, main, 44, ws))
