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
                    data['token'] != token):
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
    return dict(unicast_copy=total, rings=rings, original_matches=original, receiver_ordered=r==s,
                receiver_payloads_verified=bool(r) and payload_ok,
                window_status=binding, tdma_matches=copy if complete else None,
                state=row['state'], generation=row['generation'], direction=direction,
                receiver_missing=sorted(all_ids-set(r)) if r else None, receiver_duplicates=len(r)-len(set(r)),
                tdma_missing=([i for i in range(32) if not (matched >> i) & 1]
                              if complete else None),
                tdma_duplicates=row['duplicates'] if complete else None, tdma_corrupt=(
                    row['corrupt'] if binding == 'matched' and row['attempts'] else None),
                train_matches=bool(original and complete and copy))
