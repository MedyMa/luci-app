# SPDX-License-Identifier: GPL-2.0-only
"""Linux cloud build host, cc and libjson-c-dev. No router or live counters needed."""
import fcntl
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class NativeReaders(unittest.TestCase):
    def test_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args):
                return subprocess.check_output(args, cwd=tmp, timeout=30)

            def build(name, src, *extra):
                run("cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-I", ROOT / "src", ROOT / src, "-o", name, *extra)

            build("fixture", "tests/fixture.c")
            run("./fixture", "ring")
            build("reader", "src/reader.c", '-DHISTORY_PATH="ring"')
            args = ("./reader", "net", "lan", "br-lan", "4", "350000")
            self.assertEqual(json.loads(run(*args))["lan"][-1], [350000, 70, 140])
            with (Path(tmp) / "ring").open("r+b") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                self.assertEqual(json.loads(run(*args)), {})
            for radio in (0, 1):
                build("native", "tests/native.c", f"-DDPDK_RADIO={radio}", "-ljson-c")
                run("./native")


if __name__ == "__main__":
    unittest.main()
