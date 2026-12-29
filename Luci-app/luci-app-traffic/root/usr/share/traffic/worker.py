#!/usr/bin/python3
"""Collector-owned interpreter. One request at a time, no shared RPC endpoint."""
import json
from itertools import zip_longest
import os
import select
import signal
import stat
import sys
import time


def compare(state):
    """Compare unordered lifetimes and the ordered credit/delta association."""
    os.chdir(state)

    with open('native.json') as native, open('conntrack.json.new') as reference:
        status = json.load(native)
        if status != json.load(reference):
            return False
    if status['ct_sources']['coverage'] != 'unavailable':
        # The classifier consumes credits in lockstep. Sorting both files
        # independently would approve a permutation that loses PPE proof.
        tick = str(status['sample_mono_ms']).encode()
        with open('native.delta', 'rb') as flows, open('native.sources', 'rb') as tags:
            for flow, tag in zip_longest(flows, tags):
                if not flow or not tag:
                    return False
                fields = tag.rstrip(b'\n').split(b'\t')
                if len(fields) != 8 or fields[0] != tick or fields[1:4] != flow.rstrip(b'\n').split(b'\t'):
                    return False

    def rows(path, optional=False):
        try:
            with open(path, 'rb') as stream:
                values = stream.readlines()
        except FileNotFoundError:
            if optional:
                return []
            raise
        for i, row in enumerate(values):
            if row.startswith(b'@closed\t'):
                head, cursor, *rest = row.rstrip(b'\n').split(b'\t')
                values[i] = b'\t'.join([head, cursor, *sorted(rest)]) + b'\n'
        return sorted(values)

    for suffix, path in [('delta', 'flow.delta'), ('sources', 'flow.sources'), ('state', 'flow.new')]:
        if rows('native.' + suffix) != rows(path, suffix != 'state'):
            return False
    return True


def prepare(state):
    # The collector and worker both hold the collector lock. A hard stop
    # can leave pipes behind, but restarts should not accumulate directories.
    folder = os.path.abspath(os.path.join(state, 'worker'))
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise
        for name in ('in', 'out', 'request'):
            try:
                os.unlink(os.path.join(folder, name))
            except FileNotFoundError:
                pass
    for name in ('in', 'out'):
        os.mkfifo(os.path.join(folder, name), 0o600)
    print(folder)


def handle_request(state, request, op, started, catalogue_cache, identity, window):
    # Request buffers, neighbour dumps and options live for one job only.
    with open(request, 'rb') as stream:
        raw = stream.read(524289)
    if len(raw) > 524288 or not raw.endswith(b'\0'):
        raise ValueError('invalid collector request')
    fields = raw.split(b'\0', 12 if op == 'identity' else 3)
    del raw
    if fields.pop() or len(fields) != (11 if op == 'identity' else 2):
        raise ValueError('invalid collector fields')
    args = [os.fsdecode(item) for item in fields]
    del fields
    if op == 'identity':
        mode, dev, agh, log, limit, dump, project, cap, veto4, veto6, local = args
        # Avoid accumulating putenv strings or passing neighbour lists
        # into unrelated subprocesses over the lifetime of this worker.
        options = dict(TRAFFIC_ACTIVE_HINTS=project, TRAFFIC_NAME_LIMIT=cap,
                       TRAFFIC_VETO4=veto4, TRAFFIC_VETO6=veto6, TRAFFIC_LOCAL=local)
        return identity.enrich(state, mode, dev, agh, log, limit, dump, started + 2, options)
    mode, interval = args
    os.chdir(state)
    return window.publish_current(mode, int(interval), catalogue_cache)


def serve(state, folder, parent):
    import identity
    import window

    state = os.path.abspath(state)
    request = os.path.abspath(os.path.join(folder, 'request'))
    home = os.getcwd()
    catalogue_cache = {}
    os.umask(0o077)
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    print('ready', flush=True)
    # Bound allocator high-water marks even after repeated large DNS bursts.
    for job in range(4096):
        while not select.select([0], [], [], 2)[0]:
            if os.getppid() != parent:
                return
        op = sys.stdin.readline().rstrip('\n')
        if op not in ('identity', 'window') or os.getppid() != parent:
            return
        signal.alarm(3 if op == 'identity' else 2)
        started = time.monotonic()
        try:
            result = handle_request(state, request, op, started, catalogue_cache, identity, window)
        except Exception as exc:
            # Identify the failed check without logging client data or paths
            # from the request or exception message.
            tb = exc.__traceback__
            while tb.tb_next is not None:
                tb = tb.tb_next
            location = os.path.basename(tb.tb_frame.f_code.co_filename)
            print('traffic worker:', op, type(exc).__name__,
                  f'{location}:{tb.tb_lineno}', file=sys.stderr)
            print('failed', flush=True)
            return
        finally:
            os.chdir(home)
        signal.alarm(0)
        print(('last ' if job == 4095 else 'ok ') + result, flush=True)


if __name__ == '__main__':
    if sys.argv[1] == '--compare':
        sys.exit(0 if compare(sys.argv[2]) else 1)
    elif sys.argv[1] == '--prepare':
        prepare(sys.argv[2])
    else:
        serve(sys.argv[1], sys.argv[2], int(sys.argv[3]))
