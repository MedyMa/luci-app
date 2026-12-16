#!/usr/bin/env python3
"""Compare sequence headers exported separately by sender, receiver and mirror."""
import argparse
import json
import re
import stat
from pathlib import Path

MAX_PACKETS = 1_000_000

def read_sequences(path):
    seen = set()
    count = 0
    highest = -1
    reorders = 0
    with Path(path).open('rb') as stream:
        while line := stream.readline(64):
            count += 1
            if count > MAX_PACKETS:
                raise ValueError(f'{path}: more than {MAX_PACKETS} records')
            if not re.fullmatch(rb'(?:0|[1-9][0-9]{0,9})(?:\r?\n)?', line):
                raise ValueError(f'{path}:{count}: expected a decimal uint32 sequence')
            seq = int(line)
            if seq > 4294967295:
                raise ValueError(f'{path}:{count}: overflow')
            if seq not in seen:
                # Count each late unique ID, not only adjacent descents.
                reorders += seq < highest
                highest = max(highest, seq)
                seen.add(seq)
    return seen, count - len(seen), reorders

def compare(sent, received, mirrored):
    s, sd, sr = sent
    r, rd, rr = received
    m, md, mr = mirrored
    if not s or sd or sr:
        raise ValueError('sender list must be nonempty and strictly increasing (no wrap)')
    complete = s == r == m and not (rd or md)
    # Only transmitted IDs are meaningful when comparing the two captures.
    shared = len(s & r & m)
    receiver_only = len(s & r) - shared
    mirror_only = len(s & m) - shared
    return {'sent_unique': len(s), 'received_unique': len(r), 'mirrored_unique': len(m),
            'seen_at_both': shared, 'receiver_only': receiver_only,
            'mirror_only': mirror_only, 'missing_at_both': len(s)-shared-receiver_only-mirror_only,
            'missing_at_receiver': len(s-r), 'missing_at_mirror': len(s-m),
            'unexpected_at_receiver': len(r-s), 'unexpected_at_mirror': len(m-s),
            'receiver_duplicates': rd, 'mirror_duplicates': md,
            'receiver_reorder_events': rr, 'mirror_reorder_events': mr,
            'complete': complete, 'ids_match_exactly': complete and not (rr or mr)}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-reorder', action='store_true',
                        help='require complete, duplicate-free IDs but allow out-of-order delivery')
    parser.add_argument('sender')
    parser.add_argument('receiver')
    parser.add_argument('mirror')
    args = parser.parse_args()
    try:
        paths = (args.sender, args.receiver, args.mirror)
        info = [Path(path).stat() for path in paths]
        if any(not stat.S_ISREG(st.st_mode) for st in info):
            raise ValueError('expected three regular capture files')
        if len({(st.st_dev, st.st_ino) for st in info}) != 3:
            raise ValueError('sender, receiver and mirror must be separate files')
        report = compare(*(read_sequences(f) for f in paths))
    except (OSError, ValueError) as error:
        parser.exit(2, f'{error}\n')
    report['strict_order'] = not args.allow_reorder
    report['passed'] = report['complete' if args.allow_reorder else 'ids_match_exactly']
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1

if __name__ == '__main__':
    raise SystemExit(main())
