# SPDX-License-Identifier: Apache-2.0
"""Serialize the watched collector and the first reader after an idle period."""
import fcntl
import json
import os
import subprocess
import sys
import time

LIMIT = 131072


def uptime():
    with open(os.environ.get('TRAFFIC_PROC_UPTIME', '/proc/uptime')) as stream:
        return int(float(stream.read(64).split()[0]) * 1000)


def valid(data):
    return (isinstance(data, dict) and type(data.get('schema')) is int
            and data['schema'] in (2, 3, 4)
            and all(isinstance(data.get(k), dict) for k in ('npu', 'tunnels', 'accounting')))


def fresh(path, now):
    try:
        with open(path, 'rb') as cache:
            raw = cache.read(LIMIT + 1)
        if len(raw) > LIMIT:
            return False
        data = json.loads(raw)
        tick = data.get('sample_mono_ms') if valid(data) else None
        return type(tick) is int and 0 <= tick <= now < tick + 15000
    except (ValueError, OSError):
        return False


def refresh(directory, provider, mode):
    path = os.path.join(directory, 'npu.json')
    reader = mode == 'read'
    if reader and fresh(path, uptime()):
        return
    with open(os.path.join(directory, 'npu.lock'), 'a') as lock:
        deadline = time.monotonic() + (0.4 if reader else 0)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(.025)
        started = uptime()
        if reader and fresh(path, started):
            return
        # Age starts before the mailbox read, including provider latency.
        wall = int(time.time())
        raw = subprocess.check_output(['timeout', '2' if reader else '12', provider],
                                      stderr=subprocess.DEVNULL)
        if len(raw) > LIMIT or uptime() < started:
            return
        data = json.loads(raw)
        if not valid(data) or any(k in data for k in ('age_ms', 'sample_mono_ms', 'sampled_at')):
            return
        data.update(sampled_at=wall, sample_mono_ms=started)
        raw = json.dumps(data, separators=(',', ':'), allow_nan=False).encode() + b'\n'
        if len(raw) <= LIMIT:
            with open(path + '.new', 'wb') as stream:
                stream.write(raw)
            os.replace(path + '.new', path)


if __name__ == '__main__':
    try:
        refresh(*sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        # The reader returns the original snapshot with its original age.
        pass
