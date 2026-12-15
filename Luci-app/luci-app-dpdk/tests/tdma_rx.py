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

    def test_incomplete_or_inconsistent(self):
        self.assertIsNone(read_rx(3, lambda data: data[:-1]))
        self.assertIsNone(read_rx(3, lambda data: data.replace("3 512", "2 512")))
        for invalid in ("52 2", "0 2", "51 513", "51 0", "51 1 1"):
            with self.subTest(quality=invalid):
                self.assertIsNone(read_rx(3, lambda data: data.replace("51 2", invalid)))
        self.assertIsNone(read_rx(2, lambda data: data.replace("3 2 1 256", "3 2 0 256")))


if __name__ == "__main__":
    unittest.main()
