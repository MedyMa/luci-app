#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""Endpoint helper for an isolated, authorised test LAN. No router changes."""
import argparse
import hashlib
import ipaddress
import sys
import json
import socket
import struct
import time

PORT = 47988


def payload(token, seq, size):
    if not (0 < token < 2**32 and 0 <= seq < 32 and 22 <= size <= 1530 and size % 4 == 2):
        raise ValueError('invalid train')
    seed = token ^ (seq * 0x01010101)
    return b'TD' + struct.pack('<III', token, seq, size) + b''.join(
        struct.pack('<I', (seed + i*0x9e3779b9) & 0xffffffff)
        for i in range(1, (size-14)//4+1))


def packet(token, seq):
    return payload(token, seq, (50, 126, 510, 1402)[seq % 4])


def decode(data):
    if not data.startswith(b'TD') or len(data) < 14:
        return None
    token, seq = struct.unpack_from('<II', data, 2)
    if token and seq < 32 and data == packet(token, seq):
        return token, seq
    return None


def receipt(token, seq, data, side):
    return dict(token=token, seq=seq, side=side, size=len(data),
                sha256=hashlib.sha256(data).hexdigest())


def window_status(ack, progress, row, request):
    # request is a fresh local challenge. Only the live authenticated stream
    # can supply ack and progress. Never infer them from a pasted seal.
    def identity(x):
        return (type(x) is str and len(x) == 32 and x != '0'*32 and
                all(c in '0123456789abcdef' for c in x))
    if not identity(request) or not isinstance(progress, dict):
        return 'insufficient'
    gen = progress.get('generation')
    if (progress.get('state') != 'rx-progress' or type(gen) is not int or
            not 0 < gen < 0xffffffff or not identity(ack.get('arm_id'))):
        return 'insufficient'
    for part in (ack, progress, row):
        if (part.get('request_id') != request or part.get('arm_id') != ack['arm_id'] or
                type(part.get('token')) is not int or part['token'] != row['token']):
            return 'identity-mismatch'
    return 'matched' if gen == row['generation'] else 'generation-mismatch'


def ring_status(row):
    """Check a train receipt at router export time, independent of the endpoints."""
    window = row.get('window')
    if not isinstance(window, dict) or 'train_rings' not in window:
        return 'unavailable'
    data = window['train_rings']
    if (not isinstance(data, list) or len(data) != 56 or
            any(type(v) is not int or not 0 <= v < 2**32 for v in data)):
        return 'mismatch'
    version, generation, token, source, age, batches, crx, drx = data[:8]
    if age >= 5000:
        return 'expired'
    masks = window.get('rings')
    copies = window.get('asm_copy' if source else 'unicast_copy')
    if (version != 1 or not 0 < generation < 0xffffffff or not token or
            type(row.get('generation')) is not int or type(row.get('token')) is not int or
            ('asm_source' in row and (type(row['asm_source']) is not int or not source)) or
            generation != row.get('generation') or token != row.get('token') or
            source != row.get('asm_source', 0) or (crx | drx) >= 16 or
            not isinstance(masks, dict) or not isinstance(copies, dict)):
        return 'mismatch'
    # Fields 7..9 are per-direction sequence bitmaps, not counts.
    totals = [0]*12
    expected = dict(crx=crx, drx=drx, frames=0, wdma=0, copies=0, marked=0)
    incomplete = False
    for i in range(4):
        values = data[8+12*i:20+12*i]
        attempts, frames, wdma, n, size, marked, corrupt, up, down, peer, rejected, partial = values
        bits = up | down | peer
        unique = bin(bits).count('1')
        if (not 0 <= corrupt <= marked <= wdma <= frames <= attempts <= 512 or
                frames + rejected > attempts or not rejected <= partial <= attempts or
                not marked-corrupt <= n <= wdma-corrupt or not 16*n <= size <= 1600*n or
                sum(bin(m).count('1') for m in (up, down, peer)) > marked-corrupt or
                bool(bits) != bool(marked-corrupt) or
                (source and (down or peer or n != marked-corrupt))):
            return 'mismatch'
        minimum = sum(42 + len(packet(token, j)) for j in range(32) if bits & (1 << j))
        if size < minimum + 16*(n-unique):
            return 'mismatch'
        incomplete |= not 0 < attempts < 512 or bool(partial or corrupt or rejected)
        for j, v in enumerate(values):
            if 7 <= j <= 9:
                totals[j] |= v
            else:
                totals[j] += v
        for k, v in (('frames', frames), ('wdma', wdma), ('copies', n), ('marked', bits)):
            if v:
                expected[k] |= 1 << i

    def matches(obj, pairs):
        return all(type(obj.get(k)) is int and obj[k] == v for k, v in pairs)
    if (not matches(masks, expected.items()) or not matches(copies, zip(('frames','bytes'), totals[3:5])) or
            not matches(row, zip(('attempts','tdma','wdma'), totals[:3])) or
            not matches(row, zip(('marked','corrupt','up','down','peer'), totals[5:10])) or
            not matches(window, (('attempts', totals[0]), ('rejected', totals[10]),
                                 ('partial', totals[11]), ('cx0_batches', batches),
                                 ('moved_rings', bin(crx | drx).count('1'))))):
        return 'mismatch'
    if (row.get('state') != 'seen' or row.get('duplicates') != 0 or
            totals[5] != bin(totals[7] | totals[8] | totals[9]).count('1')):
        return 'incomplete'
    if incomplete or not matches(window, (('limit_rings', 0), ('unchecked_moved', 0))):
        return 'incomplete'
    return 'correlated'


def compare(sent, received, report, direction, *, request=None, progress=None):
    if len(report) != 2 or report[0].get('state') != 'armed':
        raise ValueError('missing acknowledgement or seal')
    row = report[1]
    if 'asm_source' in row or (isinstance(row.get('window'), dict) and 'asm_copy' in row['window']):
        raise ValueError('multicast receipt in unicast test')
    token = row.get('token')
    if (type(token) is not int or not 0 < token < 2**32 or token != report[0]['token']
            or row.get('state') not in ('seen','invalid','absent','limited','unobserved')):
        raise ValueError('wrong train or unavailable')
    if direction not in ('up','down','peer'):
        raise ValueError('bad direction')
    def ids(rows):
        result = []
        for data in rows:
            if (type(data.get('seq')) is not int or data['seq'] not in range(32) or
                    type(data.get('token')) is not int or data['token'] != token):
                raise ValueError('bad sequence or unrelated train')
            result.append(data['seq'])
        return result
    s, r = ids(sent), ids(received)
    all_ids = set(range(32))
    if s != list(range(32)):
        raise ValueError('missing, reordered or repeated sender ID')
    def verified(rows, side):
        return all(item == receipt(token, item['seq'], packet(token, item['seq']), side)
                   for item in rows)
    if not verified(sent, 'tx'):
        raise ValueError('missing or incorrect sender payload evidence')
    payload_ok = verified(received, 'rx')
    for k in ('generation','up','down','peer','attempts','unique','marked','corrupt',
              'duplicates','wdma','tdma'):
        if type(row.get(k)) is not int or not 0 <= row[k] <= 0xffffffff:
            raise ValueError('invalid counter')
    if (row['state']=='seen' and (not row['unique'] or row['corrupt']) or
        row['state']=='absent' and (not row['attempts'] or row['marked']) or
        row['state']=='unobserved' and row['attempts'] or
        row['state']=='invalid' and not row['corrupt']):
        raise ValueError('inconsistent observation')
    mask = row['up'] | row['down'] | row['peer']
    if (not 0 < row['generation'] < 0xffffffff or
            not row['marked'] <= row['wdma'] <= row['tdma'] <= row['attempts'] <= 2048 or
            row['unique'] != bin(mask).count('1') or
            sum(bin(row[k]).count('1') for k in ('up','down','peer')) > row['marked']-row['corrupt'] or
            row['marked'] != row['corrupt']+row['unique']+row['duplicates']):
        raise ValueError('counter mismatch')
    matched = row[direction]
    observed = row['state'] == 'seen' and not row['duplicates'] and not row['corrupt']
    original = (s == r and payload_ok) if r else None
    copy = observed and matched == 0xffffffff
    binding = window_status(report[0], progress, row, request)
    complete = binding == 'matched' and row['state'] in ('seen','absent') and row['attempts'] > 0
    # Same generation only. These totals INCLUDE the test datagrams.
    window = row.get('window')
    total = window.get('unicast_copy') if complete and isinstance(window, dict) else None
    if total is not None:
        if not isinstance(total, dict):
            raise ValueError('invalid unicast counters')
        n, size = total.get('frames'), total.get('bytes')
        if (type(n) is not int or type(size) is not int or
                not row['marked']-row['corrupt'] <= n <= row['wdma']-row['corrupt'] or
                not 16*n <= size <= 1600*n):
            raise ValueError('inconsistent unicast counters')
        total = dict(frames=n, bytes=size, other_frames=n-row['marked']+row['corrupt'])
    rings = window.get('rings') if complete and isinstance(window, dict) else None
    if rings is not None:
        if (not isinstance(rings, dict) or (total is None and row['tdma']) or
                not all(type(rings.get(k)) is int and 0 <= rings[k] < 16
                        for k in ('frames','wdma','copies','marked','crx','drx')) or
                rings['marked'] & ~rings['copies'] or rings['copies'] & ~rings['wdma'] or
                rings['wdma'] & ~rings['frames'] or
                any(bool(rings[key]) != bool(count) or bin(rings[key]).count('1') > count
                    for key, count in (('frames', row['tdma']), ('wdma', row['wdma']),
                                       ('copies', total['frames'] if total else 0), ('marked', row['marked'])))):
            raise ValueError('inconsistent unicast ring masks')
        if any(window.get(k) for k in ('partial','rejected','limit_rings','unchecked_moved')):
            raise ValueError('incomplete unicast observation')
    status = ring_status(row) if complete else 'unavailable'
    sequence_match = bool(original and complete and copy)
    return dict(unicast_copy=total, rings=rings, original_matches=original, receiver_ordered=r==s,
                ring_status=status, sequence_matches=sequence_match, hardware_fork_verified=False,
                receiver_payloads_verified=bool(r) and payload_ok,
                window_status=binding, tdma_matches=copy if complete else None,
                state=row['state'], generation=row['generation'], direction=direction,
                receiver_missing=sorted(all_ids-set(r)) if r else None, receiver_duplicates=len(r)-len(set(r)),
                tdma_missing=([i for i in range(32) if not (matched >> i) & 1]
                              if complete else None),
                tdma_duplicates=row['duplicates'] if complete else None, tdma_corrupt=(
                    row['corrupt'] if binding == 'matched' and row['attempts'] else None),
                train_matches=sequence_match and status == 'correlated')
