#!/usr/bin/env python3
"""Exercise the boot and RPC paths offline. No network access or persistent system writes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch
import fcntl
import json
from io import StringIO
import os
import runpy
import signal
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
PORT = dict(sample=True, name='br-lan', index=18)
SAMPLE = dict(frames=42, bytes=2560, ipv4=40, ipv6=2, arp=0, tagged=0,
              duration_ms=2001, limited=False, npu_frames=35, classifier='fallback')


class Restore(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        self.file = path / 'dpdk-monitor'
        self.sample = path / 'sample'
        self.lock = path / 'lock'
        self.r = runpy.run_path(str(ROOT / 'root/usr/libexec/rpcd/luci.dpdk'))['restore'].__globals__
        self.run = Mock()
        self.clock = 0
        self.child = MagicMock(returncode=0)
        self.child.__enter__.return_value = self.child
        self.child.communicate.return_value = (json.dumps(SAMPLE), None)
        self.r.update(PREFERENCE=str(self.file), SAMPLE=str(self.sample), LOCK=str(self.lock),
                      run=self.run, interfaces=Mock(return_value={'lan': PORT, 'wan': PORT}),
                      status=Mock(return_value=dict(mode='normal', engine=True, conflicts=[], saved_source=None)),
                      time=Mock(monotonic=lambda: self.clock, sleep=self.sleep), returns=lambda: None,
                      observe=lambda *_: None, pair_active=lambda: False, dma_reserved=lambda: False,
                      service=lambda: ('monitor', os.getpid()), live_load=lambda: 95000,
                      npu_load=lambda: (95000, 15))
        for p in (patch.object(subprocess, 'Popen', return_value=self.child),
                  patch.object(signal, 'signal')):
            p.start()
            self.addCleanup(p.stop)

    def sleep(self, duration):
        self.clock += duration
        if duration == 0.1 and self.sample.exists():
            raise StopIteration

    def test_legacy_or_clean_is_normal(self):
        self.sample.write_text('{"source":"wan"}')
        self.r['restore']()
        self.assertIsNone(self.r['saved_source']())
        self.run.assert_not_called()
        self.r['interfaces'].assert_not_called()

    def test_unsafe_or_corrupt_never_started(self):
        for key in ('', 'LAN', 'lab', 'isolated', 'dpdkmirror0', 'full', 'dma',
                    'eth0', 'lan\nwan', 'lan\x00', 'wan\n', 'lan; exit 1'):
            self.file.write_bytes((key + '\n').encode())
            self.r['restore']()
        self.file.unlink()
        self.sample.write_text('wan\n')
        self.file.symlink_to(self.sample)
        self.r['restore']()
        self.run.assert_not_called()
        self.r['interfaces'].assert_not_called()

    def test_pending_not_saved(self):
        self.assertEqual(self.r['call']('monitor', {'source': 'lan'}), {'ready': 'pending'})
        self.assertFalse(self.file.exists())

    def test_sample_cpu_fallback_persists_once(self):
        with self.assertRaises(StopIteration):
            self.r['monitor_loop']('lan')
        self.assertEqual(self.file.read_bytes(), b'lan\n')
        self.r['remember']('lan')
        self.run.assert_called_once_with(self.r['INIT'], 'enable')
        row = self.r['current_sample'](os.getpid())
        self.assertTrue(row['stats']['reduced'])
        self.assertEqual(row['stats']['classifier'], 'fallback')
        self.assertEqual(row['stats']['frames']-row['stats']['npu_frames'], 7)

    def test_observer_windows(self):
        # Observation is optional and uses the preceding load reading.
        for load, state in ((0, 'unavailable'), (94999, 'unavailable'),
                            (95000, 'throttled'), (None, 'load_unknown')):
            with self.subTest(load=load):
                self.r.update(live_load=lambda: load, npu_load=lambda: (load, 0),
                              observe=Mock(return_value=None))
                seen = []

                def advance(duration):
                    self.clock += duration
                    if duration == 0.1:
                        row = self.r['current_sample'](os.getpid())
                        if not seen or row['time'] != seen[0]['time']:
                            seen.append(row)
                        if len(seen) == 2:
                            raise StopIteration

                self.r['time'].sleep = advance
                with self.assertRaises(StopIteration):
                    self.r['monitor_loop']('lan')
                self.assertEqual([r['stats']['rx_observer'] for r in seen], ['load_unknown', state])
                paths = [c.args[1] for c in self.r['observe'].call_args_list]
                self.assertEqual(paths.count('/proc/npu/mirror-rx'), int(state == 'unavailable'))

    def test_rx_window_round_trip(self):
        # The first sample has no load history. Subsequent windows are
        # independently observed, including idle and incomplete snapshots.
        self.r.update(live_load=lambda: 0, npu_load=lambda: (0, 15), ppe_snapshot=lambda: None)
        rows = iter(['0' + ' 0' * 11, '0 1 0 0 0 0 0 0 0 0 1 1',
                     '0 1 0 0 0 0 0 0 0 0 0 1', '0 2 1 64 0 1 1 0 0 0 0 2'])
        def observer(stack, path):
            if path.endswith('mirror-rx'):
                data = [next(rows)] + [str(i) + ' 0' * 11 for i in (1, 2, 3)]
                return StringIO('# tdma-rx-v1 ' + self.r['RX_FIELDS'] + '\n' + '\n'.join(data) + '\n')
        snapshots = {}
        def advance(duration):
            self.clock += duration
            row = self.r['current_sample'](os.getpid())
            self.assertEqual(row['stats'], self.r['snapshot']()['stats'])
            snapshots[row['time']] = row['stats']
            if len(snapshots) == 5:
                raise StopIteration
        self.r['observe'] = observer
        self.r['time'].sleep = advance
        with self.assertRaises(StopIteration):
            self.r['monitor_loop']('lan')
        self.assertEqual([s['rx_observer'] for s in snapshots.values()],
                         ['load_unknown', 'idle', 'incomplete', 'sampled', 'sampled'])
        self.assertEqual([s['mirror_observation']['tdma'] for s in snapshots.values()],
                         ['load_unknown', 'idle', 'incomplete', 'limited', 'limited'])
        self.assertEqual(self.r['snapshot']()['stats']['tdma_rx']['frames'], 1)
        self.clock += 8
        self.assertNotIn('stats', self.r['snapshot']())

    def test_first_sample_racing_launch(self):
        with patch.object(fcntl, 'flock', side_effect=[BlockingIOError(), None]) as lock:
            with self.assertRaises(StopIteration):
                self.r['monitor_loop']('lan')
        self.assertEqual(lock.call_count, 2)
        self.assertEqual(self.r['saved_source'](), 'lan')

    def test_first_sample_busy_is_bounded(self):
        with self.lock.open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.r['monitor_loop']('wan')
        self.assertAlmostEqual(self.clock, 1)
        self.assertFalse(self.file.exists())

    def test_restore_instance_never_masks_monitor_or_lab(self):
        service = runpy.run_path(str(ROOT / 'root/usr/libexec/rpcd/luci.dpdk'))['service']
        service.__globals__['run'] = self.run
        instances = {'restore': {'running': True, 'pid': 2}}
        def check(expected):
            self.run.return_value = json.dumps({'dpdk': {'instances': instances}})
            self.assertEqual(service(), expected)
        check(('normal', None))
        instances['monitor'] = {'running': True, 'pid': 3}
        check(('monitor', 3))
        instances['restore']['running'] = False
        check(('monitor', 3))
        instances['lab'] = {'running': True, 'pid': 4}
        check(('conflict', 3))

    def test_cancellation_does_not_rearm(self):
        self.r['service'] = lambda: ('normal', None)
        self.r['monitor_loop']('lan')
        self.assertFalse(self.file.exists())
        self.assertFalse(self.sample.exists())

    def test_interface_changed_during_sample(self):
        self.r['interfaces'].side_effect = [{'wan': PORT}, {'wan': PORT}, {'wan': dict(PORT, index=21)}]
        self.r['monitor_loop']('wan')
        self.assertFalse(self.file.exists())
        self.assertFalse(self.sample.exists())

    def test_invalid_or_timed_out(self):
        for record in (dict(SAMPLE, frames=1), dict(SAMPLE, npu_frames=43), {}):
            self.child.communicate.return_value = (json.dumps(record), None)
            with self.assertRaises(ValueError):
                self.r['monitor_loop']('lan')
        def timeout(timeout=None):
            if timeout:
                self.clock += timeout
                raise subprocess.TimeoutExpired('dpdk', timeout)
        self.child.communicate.side_effect = timeout
        with self.assertRaises(subprocess.TimeoutExpired):
            self.r['monitor_loop']('wan')
        self.child.kill.assert_called_once()
        self.assertFalse(self.file.exists())
        self.assertFalse(self.sample.exists())

    def test_retries_until_netifd_and_forgets_stale_sample(self):
        self.file.write_text('wan\n')
        self.sample.write_text('stale')
        self.r['interfaces'].side_effect = [ValueError(), {}, {'wan': PORT}, {'wan': PORT}]
        self.r['restore']()
        self.assertEqual(self.clock, 2)
        self.run.assert_called_once_with(self.r['INIT'], 'start', 'monitor', 'wan')
        self.assertFalse(self.sample.exists())

    def test_link_timeout_keeps_choice(self):
        self.file.write_text('lan\n')
        self.r['interfaces'].return_value = {'lan': dict(PORT, sample=False)}
        self.r['restore']()
        self.assertEqual(self.clock, 60)
        self.assertEqual(self.r['saved_source'](), 'lan')
        self.run.assert_not_called()

    def test_recheck_cancellation(self):
        self.file.write_text('lan\n')
        def changed():
            self.file.unlink()
            return {'lan': PORT}
        self.r['interfaces'].side_effect = changed
        self.r['restore']()
        self.run.assert_not_called()

    def test_boot_lock_contention(self):
        self.file.write_text('lan\n')
        with self.lock.open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.r['restore']()
        self.run.assert_not_called()

    def test_busy_or_dma_blocks_restore(self):
        self.file.write_text('lan\n')
        for options in (dict(mode='isolated'), dict(mode='monitor'), dict(mode='conflict'),
                        dict(engine=False), dict(conflicts=['DMA'])):
            self.r['status'].return_value = dict(dict(mode='normal', engine=True, conflicts=[]), **options)
            with self.assertRaises(ValueError):
                self.r['restore']()
        self.run.assert_not_called()

    def test_confirmed_stop_only(self):
        self.file.write_text('lan\n')
        with self.assertRaises(ValueError):
            self.r['call']('stop', {})
        self.assertEqual(self.r['saved_source'](), 'lan')
        self.r['service'] = lambda: ('normal', None)
        self.r['pair_active'] = lambda: True
        with self.assertRaises(ValueError):
            self.r['call']('stop', {})
        self.assertEqual(self.r['saved_source'](), 'lan')
        self.r['pair_active'] = lambda: False
        self.assertEqual(self.r['call']('stop', {}), {})
        self.assertFalse(self.file.exists())

    def test_save_failure_keeps_last_verified_key(self):
        self.file.write_text('wan\n')
        with patch.object(os, 'replace', side_effect=OSError), self.assertRaises(OSError):
            self.r['remember']('lan')
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.assertEqual(self.r['saved_source'](), 'wan')

    def test_upgrade_list_and_boot(self):
        keep = ROOT / 'root/lib/upgrade/keep.d/luci-app-dpdk'
        self.assertEqual(keep.read_text(), '/etc/dpdk-monitor\n')
        init = (ROOT / 'root/etc/init.d/dpdk').read_text()
        self.assertIn('START=99', init)
        self.assertNotIn('respawn', init)
        self.assertNotIn('restore', self.r['METHODS'])


if __name__ == '__main__':
    unittest.main()
