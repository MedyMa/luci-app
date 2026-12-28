# SPDX-License-Identifier: GPL-2.0-only
"""Run with python3 -B tests/test_history.py on a Linux build host."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'files'))
import mtk_history as rings


class History(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        rings.PATH = str(Path(cls.temp.name) / 'ring')
        binary = str(Path(cls.temp.name) / 'fixture')
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(ROOT / 'src'),
                        str(ROOT / 'tests/fixture.c'), '-o', binary], check=True)
        subprocess.run([binary, rings.PATH], check=True)
        cls.ns = os.stat('/proc/self/ns/net').st_ino

    def ports(self, now=350000, **opts):
        port = dict(name='br-lan', index=4, up=True)
        port.update(opts)
        return rings.history(dict(sampled=now, ports=dict(lan=port)))

    def test_wrap_and_slot_identity(self):
        data = self.ports()['lan']
        self.assertEqual(len(data), 62)
        self.assertEqual(data, [(5000*i, i, 2*i) for i in range(9, 71)])
        self.assertFalse(self.ports(index=7))
        self.assertFalse(self.ports(name='br-wan'))
        self.assertFalse(self.ports(up=False))
        self.assertFalse(self.ports(now=366000))
        with patch.object(os, 'stat', return_value=SimpleNamespace(st_ino=self.ns+1)):
            self.assertFalse(self.ports())

    def test_crypto(self):
        def read(mode='auto', state='ready'):
            return rings.history(dict(mode=mode, state=state, sampled=90000), True)
        with patch.object(os, 'stat', return_value=SimpleNamespace(st_ino=41)):
            data = read()['eip']
            self.assertEqual(data, [(3000*i, str(2**55+i), str(i)) for i in range(9, 31)])
            self.assertFalse(read('cpu'))
            self.assertFalse(read(state='failed'))
        with patch.object(os, 'stat', return_value=SimpleNamespace(st_ino=42)):
            self.assertFalse(read())

    def test_reset_busy_invalid(self):
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(Path(rings.PATH).read_bytes())
            tmp.flush()
            with patch.object(rings, 'PATH', tmp.name):
                fcntl.flock(tmp, fcntl.LOCK_EX)
                self.assertFalse(self.ports())
                fcntl.flock(tmp, fcntl.LOCK_UN)
                offset = rings.BASE + (rings.AES + 7) * rings.POINT.size
                os.pwrite(tmp.fileno(), rings.POINT.pack(350000, 1, 1), offset)
                self.assertEqual(self.ports()['lan'], [(350000, 1, 1)])
                tmp.truncate(32)
                self.assertFalse(self.ports())


if __name__ == '__main__':
    unittest.main()
