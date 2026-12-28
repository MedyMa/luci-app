#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

root = Path(__file__).resolve().parents[1] / 'root'
apply = runpy.run_path(str(root / 'usr/libexec/rpcd/luci.eip197'))['apply']
env = apply.__globals__
assert env['GUARD'] in (root / 'lib/upgrade/keep.d/luci-app-eip197').read_text().splitlines()
with TemporaryDirectory() as tmp:
    marker = Path(tmp) / 'loading'
    initial = dict(loaded=False, block='')
    ready = dict(loaded=True, mode='cpu', state='ready')
    def switch(mode):
        assert marker.exists()
    env.update(GUARD=str(marker), load=Mock(return_value=''), set_mode=switch)
    for final, error in [(dict(ready, mode='auto', state='error'), 'health'),
                         (ready, 'verify'), (dict(ready, mode='auto'), '')]:
        env['status'] = Mock(side_effect=[initial, ready, final])
        assert apply('auto', True, boot=True) == error
        assert marker.exists() == bool(error)
        if error:
            assert apply('auto', True, boot=True) == 'interrupted'
            marker.unlink()
    env.update(status=Mock(return_value=initial), load=Mock(side_effect=TimeoutError))
    try:
        apply('auto', True, boot=True)
        raise AssertionError('unexpected success')
    except TimeoutError:
        pass
    assert marker.exists() and apply('auto', True, boot=True) == 'interrupted'
    env['load'].assert_called_once()
    marker.unlink()
    env['LOCK'] = str(Path(tmp) / 'lock')
    manual = dict(mode='auto', load=True)
    assert env['run_locked']('apply', dict(mode='auto', load=False)) == 'confirm'
    assert not marker.exists()
    try:
        env['run_locked']('apply', manual)
        raise AssertionError('unexpected success')
    except TimeoutError:
        pass
    assert marker.exists() and apply('auto', True, boot=True) == 'interrupted'
    env['load'].assert_called_with()
    assert env['load'].call_count == 2
    def save(field, value):
        assert marker.is_file() and (field, value) == ('mode', 'auto')
    env.update(status=Mock(side_effect=[initial, ready, dict(ready, mode='auto')]),
               save=Mock(side_effect=save), load=Mock(return_value=''))
    assert env['run_locked']('apply', manual) == ''
    env['save'].assert_called_once()
    assert not marker.exists()
print('PASS unattended startup, verification, interruption and retry guard')
