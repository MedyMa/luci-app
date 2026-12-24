# SPDX-License-Identifier: Apache-2.0
"""Serialize the watched collector and the first reader after an idle period."""
import fcntl
import json
import os
import sys
import time

LIMIT = 131072


def uptime():
    with open(os.environ.get('TRAFFIC_PROC_UPTIME', '/proc/uptime')) as stream:
        raw = stream.read(64).split()[0]
    # Use the same decimal conversion as live_clock, including truncation.
    sec, dot, frac = raw.partition('.')
    if (not sec.isascii() or not sec.isdigit() or len(sec) > 12
            or (len(sec) > 1 and sec.startswith('0'))
            or (dot and not (frac.isascii() and frac.isdigit()))):
        raise ValueError('invalid uptime')
    return int(sec) * 1000 + int((frac + '000')[:3])


def valid(data):
    return (isinstance(data, dict) and type(data.get('schema')) is int
            and data['schema'] in (2, 3, 4)
            and all(isinstance(data.get(k), dict) for k in ('npu', 'tunnels', 'accounting')))


def snapshot(path):
    try:
        with open(path, 'rb') as cache:
            raw = cache.read(LIMIT + 1)
        if len(raw) > LIMIT:
            return None
        data = json.loads(raw)
        if valid(data) and 'age_ms' not in data:
            return data
    except (ValueError, OSError, RecursionError):
        pass


def fresh(path):
    data = snapshot(path)
    tick = data.get('sample_mono_ms') if data else None
    if type(tick) is int and 0 <= tick <= uptime() < tick + 15000:
        return data


def refresh(directory, provider, mode):
    path = os.path.join(directory, 'npu.json')
    reader = mode in ('read', 'rpc')
    if reader:
        cached = fresh(path)
        if cached or not os.access(provider, os.X_OK):
            return cached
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
        if reader:
            cached = fresh(path)
            if cached:
                return cached
        # Age starts before the mailbox read, including provider latency.
        import subprocess
        started = uptime()
        wall = int(time.time())
        try:
            raw = subprocess.check_output(['timeout', '2' if reader else '12', provider],
                                          stderr=subprocess.DEVNULL)
        except subprocess.SubprocessError:
            return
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
            return data


def response(directory, data):
    # A failed refresh may leave an older but usable snapshot. Never give
    # it a new timestamp. Legacy snapshots without a boot tick pass through.
    path = os.path.join(directory, 'npu.json')
    if data is None:
        data = snapshot(path)
    if data is None:
        reason = 'collector_invalid' if os.path.exists(path) else 'collector_pending'
        return json.dumps(dict(available=False, coverage=reason))
    if 'sample_mono_ms' in data:
        tick = data['sample_mono_ms']
        now = uptime()
        if type(tick) is not int or not 0 <= tick <= now:
            raise ValueError('invalid sample time')
        data['age_ms'] = now - tick
    return json.dumps(data, separators=(',', ':'), allow_nan=False)


if __name__ == '__main__':
    result = None
    try:
        result = refresh(*sys.argv[1:])
    except (OSError, ValueError, IndexError, OverflowError, RecursionError):
        pass
    if sys.argv[3] == 'rpc':
        try:
            print(response(sys.argv[1], result))
        except (OSError, ValueError, IndexError, OverflowError, RecursionError):
            print('{"available":false,"coverage":"collector_invalid"}')
