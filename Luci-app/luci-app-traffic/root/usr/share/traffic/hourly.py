# SPDX-License-Identifier: Apache-2.0
"""Commit a single Traffic hour. Only the collector writes this journal."""
import json
import os
import stat
import sys


def copy_file(src, dst):
    with open(src, 'rb') as inp, open(dst, 'wb') as out:
        while data := inp.read(65536):
            out.write(data)


def append_once(path, batch, origin):
    # A short write or a restart between append and snapshot promotion must
    # resume this exact batch. Never truncate another writer's history.
    dev, ino, start = origin
    with open(path, 'r+b', buffering=0) as out, open(batch, 'rb') as inp:
        st = os.fstat(out.fileno())
        size = os.fstat(inp.fileno()).st_size
        existing = st.st_size - start
        if (st.st_dev, st.st_ino) != (dev, ino) or not 0 <= existing <= size:
            raise ValueError('history changed during commit')
        out.seek(start)
        while existing:
            n = min(existing, 65536)
            block = inp.read(n)
            if len(block) != n or out.read(n) != block:
                raise ValueError('inconsistent partial history')
            existing -= n
        while data := inp.read(65536):
            if out.write(data) != len(data):
                raise OSError('short history write')
        os.fsync(out.fileno())


def commit(state, directory, prepare):
    arch = os.path.join(state, 'arch')
    stage = os.path.join(arch, 'staging')
    job = os.path.join(arch, 'pending')
    directory = os.path.realpath(directory)
    history = ('hourly.tsv', 'series1h.tsv')
    baselines = ('ac.tsv', 'clients.tsv', 'totals.tsv', 'router', 'wan.snap', 'hour')
    if prepare:
        for name in baselines[:3]:
            copy_file(os.path.join(state, name), os.path.join(stage, name))
        origins = {}
        for name in history:
            with open(os.path.join(directory, name), 'ab') as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError('invalid history file')
                origins[name] = (st.st_dev, st.st_ino, st.st_size)
        with open(os.path.join(stage, 'journal'), 'w') as f:
            json.dump([directory, origins], f)
        os.rename(stage, job)
    with open(os.path.join(job, 'journal')) as f:
        target, origins = json.load(f)
    if directory != target:
        raise ValueError('history directory changed during commit')
    for name in history:
        append_once(os.path.join(directory, name), os.path.join(job, name), origins[name])
    # No running total may be consumed twice. The collector finishes an
    # interrupted promotion before starting another scan. Keep the exact
    # bytes until both archive appends and all snapshot renames succeeded.
    for name in baselines:
        dest = os.path.join(state if name == 'hour' else arch, name)
        copy_file(os.path.join(job, name), dest + '.new')
        os.replace(dest + '.new', dest)
    try:
        os.unlink(os.path.join(state, 'cur.hour'))
    except FileNotFoundError:
        pass
    os.rename(job, stage)


def lock_collector():
    import fcntl
    import time

    # flock is attached to the shell's open file description.
    for attempt in range(61):
        try:
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if attempt == 60:
                sys.exit('traffic collector already active')
            time.sleep(0.1)


if __name__ == '__main__':
    if sys.argv[1:] == ['lock']:
        lock_collector()
    else:
        commit(sys.argv[1], sys.argv[2], sys.argv[3] == 'prepare')
