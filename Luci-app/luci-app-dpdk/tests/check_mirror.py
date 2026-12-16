import importlib.util
from pathlib import Path
import tempfile
import unittest
import json
import subprocess
import sys

spec = importlib.util.spec_from_file_location('mirror', Path(__file__).resolve().parents[1] / 'tools/check-mirror.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

class MirrorTest(unittest.TestCase):
    def run_samples(self, *samples):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp, str(i)) for i in range(len(samples))]
            for path, sample in zip(paths, samples):
                path.write_bytes(sample)
            return module.compare(*(module.read_sequences(p) for p in paths))

    def test_exact(self):
        a = b'1\n2\n3\n'
        self.assertTrue(self.run_samples(a,a,a)['ids_match_exactly'])

    def test_disjoint_losses(self):
        result = self.run_samples(b'1\n2\n3\n', b'1\n3\n', b'2\n3\n8\n')
        self.assertEqual((result['missing_at_receiver'],result['missing_at_mirror'],
                          result['unexpected_at_mirror']), (1,1,1))
        self.assertFalse(result['ids_match_exactly'])

    def test_duplicate_and_reorder(self):
        result = self.run_samples(b'1\n2\n', b'2\n1\n', b'1\n1\n2\n')
        self.assertEqual((result['receiver_reorder_events'],result['mirror_duplicates']), (1,1))
        self.assertFalse(result['ids_match_exactly'])

    def test_reorder_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            sender, receiver, mirror = (Path(folder, name) for name in ('sent', 'received', 'mirror'))
            sender.write_text('1\n2\n3\n')
            for r, m, allow, expected in [('312', '123', False, 1), ('123', '312', False, 1),
                                          ('312', '123', True, 0), ('123', '312', True, 0),
                                          ('123', '1123', True, 1), ('123', '12', True, 1),
                                          ('123', '123', False, 0)]:
                receiver.write_text('\n'.join(r))
                mirror.write_text('\n'.join(m))
                args = [sys.executable, spec.origin, sender, receiver, mirror]
                if allow:
                    args.append('--allow-reorder')
                result = subprocess.run(args, capture_output=True)
                self.assertEqual(result.returncode, expected)
                self.assertEqual(json.loads(result.stdout)['passed'], expected == 0)

    def test_multiple_late_and_missing_ids(self):
        result = self.run_samples(b'1\n2\n3\n4\n5', b'4\n1\n2\n1', b'1\n3\n4\n8')
        self.assertEqual(result['receiver_reorder_events'], 2)
        self.assertEqual(result['receiver_duplicates'], 1)
        self.assertEqual(result['seen_at_both'], 2)
        self.assertEqual(result['receiver_only'], 1)
        self.assertEqual(result['mirror_only'], 1)
        self.assertEqual(result['missing_at_both'], 1)

    def test_same_file_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b, c = (Path(folder, name) for name in ('sent', 'received', 'mirror'))
            a.write_text('1\n2\n')
            b.write_text('1\n2\n')
            c.symlink_to(b)
            for mirror in (a, b, c):
                result = subprocess.run([sys.executable, spec.origin, a, b, mirror], capture_output=True)
                self.assertEqual(result.returncode, 2)

    def test_empty_capture_and_invalid_receiver(self):
        report = self.run_samples(b'1\n2', b'', b'')
        self.assertFalse(report['complete'])
        self.assertEqual(report['missing_at_both'], 2)
        for invalid in (b'01', b'0\r', b'2\n\n', b'\xff', b'1 ', b'4294967296'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.run_samples(b'1', invalid, b'1')

    def test_bad_data(self):
        for sample in (b'', b'1\n1\n', b'2\n1\n', b'-1\n', b'4294967296\n', b'1'*100):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                self.run_samples(sample, b'', b'')

    def test_boundary(self):
        a = b'0\r\n4294967295'
        self.assertTrue(self.run_samples(a,a,a)['ids_match_exactly'])

if __name__ == '__main__':
    unittest.main()
