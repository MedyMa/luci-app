#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run the real watcher with a fake clock, nft snapshots and HNAT control."""
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

watch = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'root/usr/libexec/dpdk-policy'))['watch']
env = watch.__globals__
hold = env['HOLD']
mark = 17
policy = (mark, ('rules', ()))
env.update(nft=Mock(return_value=''), transition=Mock(side_effect=[False, True]))
assert env['snapshot']() == (hold, None)
env.update(nft=Mock(side_effect=['table inet passwall', 'chain PSW_RULE {\nmeta mark set 17\n}']),
           transition=Mock(side_effect=[False, True]), identity=lambda: ())
assert env['snapshot']() == (hold, None)


class Done(Exception):
    pass


def check(states, writes, times, unreadable=False):
    elapsed, active = 0, mark
    calls, actual = [], []
    def sleep(delay):
        nonlocal elapsed
        elapsed += delay
        assert elapsed <= 8
    def write(value):
        nonlocal active
        actual.append(value)
        active = value
    def snapshot():
        if len(calls) == len(states):
            raise Done
        value = states[len(calls)]
        calls.append(elapsed)
        if isinstance(value, Exception):
            raise value
        return value
    env.update(socket=SimpleNamespace(), time=SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep),
               os=SimpleNamespace(path=SimpleNamespace(exists=lambda path: True)), current=lambda: active,
               transition=lambda: False, write=write, snapshot=snapshot)
    if unreadable:
        def read_control():
            if not elapsed:
                raise OSError
            return active
        env['current'] = read_control
    try:
        watch()
    except Done:
        pass
    assert calls == times and actual == writes, (calls, actual)


off = (0, None)
blocked = (hold, None)
check([OSError(), policy, policy], [hold, mark], [0, .5, 1.5])
check([OSError(), OSError(), policy], [hold, mark], [0, .5, 3.5])
check([off, policy], [hold, mark], [0, .5])
check([policy, policy], [hold, mark], [0, .5], unreadable=True)
check([off, off, off], [hold, 0], [0, .5, 1.5])
check([off, OSError(), off, off], [hold, 0], [0, .5, 1, 1.5])
check([off, blocked, off, off], [hold, 0], [0, .5, 1.5, 2])
check([policy] * 3, [mark], [0, 1, 2])
print('PASS transition during read, transient/persistent error, table gap, stable stop, interrupted stop, stable mark')
