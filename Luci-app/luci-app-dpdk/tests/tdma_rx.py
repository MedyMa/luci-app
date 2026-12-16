#!/usr/bin/env python3
"""Exercise the LuCI TDMA parser without opening any board interfaces."""
from io import StringIO
from pathlib import Path
import runpy
import unittest

rpc = runpy.run_path(str(Path(__file__).resolve().parents[1] / "root/usr/libexec/rpcd/luci.dpdk"))


def read_rx(version, mutate=None):
    columns = [rpc["RX_FIELDS"], rpc["WIFI_RX"], rpc["RX_QUALITY"]]
    header = "# tdma-rx-v%d %s\n" % (version, " ".join(columns[:version]))
    rows = []
    for i in range(4):
        fields = [f"{i} 512 6 384 5 4 4 1 1 1 1 1000", "3 2 1 256 2 1 1 1", f"{51-i} 2"]
        rows.append(" ".join(fields[:version]) + "\n")
    data = header + "".join(rows)
    if mutate:
        data = mutate(data)
    return rpc["hardware_counts"](None, StringIO(data)).get("tdma_rx")


class TdmaRx(unittest.TestCase):
    def test_versions(self):
        for version in (1, 2, 3):
            with self.subTest(version=version):
                stats = read_rx(version)
                self.assertEqual(stats["frames"], 24)
                self.assertEqual(stats.get("wifi_bytes"), 1024 if version >= 2 else None)
                self.assertEqual(stats.get("peak_pending"), 51 if version == 3 else None)
                self.assertEqual(stats.get("partial"), 8 if version == 3 else None)
        self.assertEqual(read_rx(3)["limit_rings"], 4)

    def test_window_quality(self):
        def quality(t):
            return rpc['observation']({'tdma_rx': t}, None, None, 'invalid')['tdma']

        def first_only(data):
            rows = data.splitlines()
            return '\n'.join(rows[:2] + [str(i) + ' 0' * 21 for i in range(1, 4)]) + '\n'

        full = read_rx(3)
        self.assertEqual(quality(full), 'limited')
        self.assertEqual(full['valid_rings'], 4)
        one = read_rx(3, first_only)
        self.assertEqual(one['attempted_rings'], 1)
        self.assertEqual(one['valid_rings'], 1)
        self.assertEqual(quality(one), 'limited')
        for attempts, rejected, partial, expected in (
                (0, 0, 0, 'idle'), (1, 0, 0, 'valid'), (1, 1, 1, 'incomplete'),
                (1, 0, 1, 'incomplete'), (512, 0, 0, 'limited')):
            def empty(data):
                row = f' {attempts}' + ' 0' * 8 + f' {rejected}' + ' 0' * 10 + f' {partial}\n'
                return data.splitlines()[0] + '\n' + ''.join(str(i) + row for i in range(4))
            t = read_rx(3, empty)
            self.assertEqual(quality(t), expected)
            self.assertEqual(t['valid_rings'], 4 if expected in ('valid', 'limited') else 0)

    def test_independent_readers(self):
        def window(row):
            return StringIO('# ppe-copy-v1 ' + rpc['COPY_FIELDS'] + '\n' + row + '\n') if row else None
        path = {'frames': 96, 'wifi': 32, 'wifi_sampled': 2, 'wifi_ipv4': 30}
        for row, expected in ((None, 'unavailable'), ('bogus', 'invalid'),
                              ('33 31 2 1 32 0 31 2 0', 'valid'),
                              ('4096 4094 2 1 32 0 4000 96 0', 'limited')):
            copies = window(row)
            hardware = rpc['hardware_counts'](copies, None)
            hardware['path_l2'] = path
            q = rpc['observation'](hardware, copies, True, 'throttled')
            self.assertEqual(q['ingress'], 'limited')
            self.assertEqual(q['ppe'], expected)
            self.assertEqual(q['wifi'], 'limited' if expected in ('valid', 'limited') else 'unavailable')
            self.assertEqual(q['tdma'], 'throttled')

    def test_incomplete_or_inconsistent(self):
        self.assertIsNone(read_rx(3, lambda data: data[:-1]))
        self.assertIsNone(read_rx(3, lambda data: data.replace("3 512", "2 512")))
        for invalid in ("52 2", "0 2", "51 513", "51 0", "51 1 1"):
            with self.subTest(quality=invalid):
                self.assertIsNone(read_rx(3, lambda data: data.replace("51 2", invalid)))
        self.assertIsNone(read_rx(2, lambda data: data.replace("3 2 1 256", "3 2 0 256")))


if __name__ == "__main__":
    unittest.main()
