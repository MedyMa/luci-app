# SPDX-License-Identifier: Apache-2.0
"""Bounded local view of the same deltas applied by classify()."""
import json
import os
import sys
import time

import unifi
from observations import address, hostname, mac, read, save

LIMIT = 48


def owners():
    result = {}
    path = 'window-devices.tsv' if os.path.isfile('window-devices.tsv') else 'devices.tsv'
    with open(path) as stream:
        for i, line in enumerate(stream):
            if i >= 8192:
                break
            ip, hw, name, wifi = line.rstrip('\n').split('\t')
            key = address(ip)
            result[key] = [mac(hw), name[:64], {'1': True, '0': False}.get(wifi)] if key not in result else None
    if path == 'devices.tsv' and os.path.isfile('affiliations.tsv'):
        with open('affiliations.tsv') as stream:
            for i, line in enumerate(stream):
                if i >= 8192:
                    break
                ip, link, owner = line.rstrip('\n').split('\t')
                item = result.get(address(ip))
                if item and item[2] is True and item[0] == mac(link):
                    item[0] = mac(owner)
                    if item[1] in (link, 'Wi-Fi ' + link):
                        item[1] = 'Wi-Fi ' + owner
    return result


# Read the cumulative ledger only. No SER reads, flow-delta grants or RX
# windows. The three snapshots have separate kernel locks, not a common cut.
PPE_PATH = '/sys/kernel/debug/hnat/accounting'
PPE_COUNTERS = ('mib_read', 'ct_written', 'bridge', 'discarded', 'unowned', 'prefill', 'no_ct')
PPE_ORDER = tuple(k+'_'+unit for k in PPE_COUNTERS for unit in ('bytes', 'packets')) + (
    'unknown_loss_events', 'read_error', 'stale_owner_events', 'baseline_rejected')
PPE_DELTA_ORDER = PPE_ORDER + ('unsettled_change_bytes', 'unsettled_change_packets')
PPE_FIELDS = set(PPE_ORDER)
PPE_FLAGS = {'paused', 'quarantine'}


def ppe_account_epoch(raw):
    # Despite its name, this timestamp is set when the whole HNAT ledger
    # is allocated. A driver reload can replace it without a new boot_id.
    # Check singleton controls before either parser can accept a stale
    # enabled line alongside a second, disabled one.
    if (raw.count(b'experimental_enabled=') != 1 or raw.count(b'poll_enabled=') != 1
            or raw.count(b'poll_active_owned_slots_total=') != 1):
        raise ValueError('ambiguous PPE polling state')
    if b'ipv6_account_' not in raw:
        return None
    fields = {}
    for line in raw.splitlines():
        if b'ipv6_account_' not in line:
            continue
        key, _, value = line.partition(b'=')
        if (key not in (b'ipv6_account_epoch', b'ipv6_account_engines', b'ipv6_account_polling')
                or key in fields or not value.isdigit() or len(value) > 20 or value.startswith(b'0')):
            raise ValueError('invalid PPE ledger metadata')
        fields[key] = int(value)
    epoch = fields.get(b'ipv6_account_epoch', 0)
    # Both parsers require all three engines and an active poller.
    if (not 0 < epoch < 1 << 64 or fields.get(b'ipv6_account_engines') != 3
            or fields.get(b'ipv6_account_polling') != 1):
        raise ValueError('incomplete or inactive PPE ledger')
    return epoch


def ppe_sample():
    with open('/proc/sys/kernel/random/boot_id') as stream:
        boot = stream.read(64).strip()
    start = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000000
    with open(PPE_PATH, 'rb') as stream:
        raw = stream.read(32769)
    end = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000000
    if not boot or len(raw) > 32768 or end-start > 250:
        raise ValueError('inactive or incomplete ledger')
    import traffic_native
    parsed = traffic_native.ppe(raw, PPE_ORDER, epoch_reader=ppe_account_epoch)
    if parsed is None:
        epoch = ppe_account_epoch(raw)
        rows = reference_ppe(raw.decode('ascii').replace('\r\n', '\n').replace('\r', '\n'))
    else:
        epoch, rows = parsed
    sample = dict(boot=boot, start=start, end=end, rows=rows)
    if epoch is not None:
        sample['account_epoch'] = epoch
    return sample


def reference_ppe(raw):
    lines = raw.splitlines()
    if (not raw.startswith('experimental_enabled=1\n') or not raw.endswith('\n') or
            not any(line.startswith('poll_active_owned_slots_total=') and line.endswith(' poll_enabled=1')
                    for line in lines)):
        raise ValueError('inactive or incomplete ledger')
    rows = {str(i): {} for i in range(3)}
    for line in lines:
        if not line.startswith('ppe='):
            continue
        fields = line.split()
        row = rows[fields[0][4:]]
        for pair in fields[1:]:
            key, _, value = pair.partition('=')
            if key in PPE_FIELDS or key in PPE_FLAGS:
                if key in row or not value.isdecimal() or len(value)>20 or int(value) >= 1<<64:
                    raise ValueError('bad counter')
                row[key] = int(value)
    for row in rows.values():
        if row.keys() != PPE_FIELDS | PPE_FLAGS or any(row.pop(k) for k in PPE_FLAGS):
            raise ValueError('incomplete PPE')
        for unit in ('_bytes', '_packets'):
            excluded = sum(row[k+unit] for k in ('unowned', 'prefill', 'no_ct'))
            if (row['discarded'+unit] != excluded or
                    row['ct_written'+unit] + row['bridge'+unit] + excluded > row['mib_read'+unit]):
                raise ValueError('inconsistent ledger')
    return rows


def ppe_interval(previous, current, tick, last_tick):
    if not current or not previous or previous['boot'] != current['boot']:
        return dict(coverage='unavailable')
    if not (last_tick <= previous['start'] <= previous['end'] < tick <= current['start'] <= current['end']
            and current['end']-tick <= 3000 and previous['end']-last_tick <= 3000):
        return dict(coverage='unaligned')
    if any(set(snapshot['rows']) != {'0','1','2'} for snapshot in (current, previous)):
        return dict(coverage='unavailable')
    # Only use the legacy comparison if neither sample has an epoch.
    if 'account_epoch' in previous or 'account_epoch' in current:
        old, new = previous.get('account_epoch'), current.get('account_epoch')
        if any(type(v) is not int or not 0 < v < 1 << 64 for v in (old, new)):
            return dict(coverage='unavailable')
        if old != new:
            return dict(coverage='reset')
    import traffic_native
    computed = traffic_native.ppe_delta(previous['rows'], current['rows'], PPE_ORDER, PPE_DELTA_ORDER)
    if computed is None:
        computed = reference_delta(previous, current)
    if isinstance(computed, str):
        return dict(coverage=computed)
    result, engines = computed
    limited = any(result[k] for k in ('unknown_loss_events','read_error','stale_owner_events',
                                       'baseline_rejected','discarded_packets','discarded_bytes'))
    return dict(coverage='limited' if limited else 'software_epochs',
                start_mono_ms=previous['end'], end_mono_ms=current['end'],
                interval_ms=current['end']-previous['end'], engines=engines, **result)


def reference_delta(previous, current):
    # CT may be flushed *after* a read. The difference in cumulative
    # remainders accounts for that handoff without inventing CPU bytes.
    result = dict.fromkeys(PPE_FIELDS, 0)
    engines = {}
    for ppe, row in current['rows'].items():
        old = previous['rows'][ppe]
        change = {}
        for key in PPE_FIELDS:
            if any(type(v) is not int or not 0 <= v < 1 << 64 for v in (row[key], old[key])):
                return 'unavailable'
            delta = row[key] - old[key]
            if delta < 0:
                return 'reset'
            change[key] = delta
            result[key] += delta
        # Equal and opposite handoffs on two PPEs can cancel in the total.
        for unit in ('_bytes', '_packets'):
            value = (change['mib_read'+unit] - change['ct_written'+unit]
                     - change['bridge'+unit] - change['discarded'+unit])
            if abs(value) >= 1 << 53:
                return 'overflow'
            change['unsettled_change'+unit] = value
        engines[ppe] = change
    for unit in ('_bytes', '_packets'):
        key = 'unsettled_change'+unit
        result[key] = sum(change[key] for change in engines.values())
    if max(abs(v) for v in result.values()) >= 1 << 53:
        return 'overflow'
    return result, engines


def credits(fields, up, down):
    if len(fields) == 4 and all(x.isdecimal() and len(x) <= 16 for x in fields):
        su, sd, pu, pd = map(int, fields)
        if su + pu <= up and sd + pd <= down:
            return [su, sd, pu, pd]
    return [0] * 4


def combine(counts, added):
    for i, value in enumerate(added):
        counts[i] += value


def sources(counts):
    up, down, su, sd, pu, pd = counts
    return dict(up=dict(software=su, ppe_written=pu, unknown=up-su-pu),
                down=dict(software=sd, ppe_written=pd, unknown=down-sd-pd))


def checked_attribution(ledger):
    fields = ('observed_bytes', 'client_bytes', 'router_bytes', 'unknown_bytes', 'unknown_orig', 'unknown_reply')
    if (not isinstance(ledger, dict) or
            any(type(ledger.get(k)) is not int or not 0 <= ledger[k] < 2**53 for k in fields) or
            ledger['observed_bytes'] != sum(ledger[k] for k in fields[1:4]) or
            ledger['unknown_bytes'] != ledger['unknown_orig'] + ledger['unknown_reply']):
        raise ValueError('invalid CT attribution')
    if ledger.get('coverage') != ('partial' if ledger['unknown_bytes'] else 'classified'):
        raise ValueError('inconsistent CT coverage')
    return {k: ledger[k] for k in (*fields, 'coverage')}


def check_source_totals(proof, ledger, sums):
    # Both CT readers partition the same observed bytes. Original/reply
    # directions can flip for inbound clients, so compare combined limits.
    limits = {}
    for key in ('software', 'ppe_written', 'unknown'):
        pair = [proof[d][key] for d in ('orig', 'reply')]
        if any(type(v) is not int or not 0 <= v < 1 << 53 for v in pair):
            raise ValueError('invalid CT source count')
        limits[key] = sum(pair)
    total = sum(limits.values())
    if (total >= 1 << 53 or (ledger is not None and total != ledger['observed_bytes'])
            or (proof['coverage'] == 'observed' and (limits['unknown'] or proof.get('rejected')))
            or sums[0] + sums[1] > total or sums[2] + sums[3] > limits['software']
            or sums[4] + sums[5] > limits['ppe_written']):
        raise ValueError('inconsistent CT source totals')


def aggregate(current, old, enabled):
    def resolve(ip):
        client = ip if ip in current else address(ip)
        owner = current.get(client)
        prior = old.get(client)
        if not owner or not prior or prior[0] != owner[0]:
            return None, None, None
        return owner[0], owner[1], owner[2] if prior[2] == owner[2] else None

    # The idle cut contains only a totals marker. Avoid importing ctypes,
    # allocating group tables and making a callback for an empty scan.
    if os.path.getsize('window.tsv') <= 16:
        return reference_groups(resolve, enabled)
    import traffic_native
    grouped = traffic_native.aggregate(resolve, enabled, LIMIT)
    if grouped is not None:
        return grouped
    return reference_groups(resolve, enabled)


def save_encoded(path, payload):
    # Reuse the exact ASCII payload checked against the rpcd budget.
    with open(path + '.new', 'w', encoding='ascii') as stream:
        stream.write(payload)
    os.replace(path + '.new', path)


def save_snapshot(end, tick, epoch, current, sample):
    # Avoid a write for every JSON token on routine scans. A full 8192-IP
    # snapshot still uses the streaming writer to cap transient memory.
    state = dict(end=end, tick=tick, epoch=epoch, owners=current, paths=1, ppe=sample)
    if len(current) > 256:
        save('window.state', state)
    else:
        save_encoded('window.state', json.dumps(state, separators=(',', ':')))


class SampleClockError(ValueError):
    """The scan and its publication no longer share a wall-clock window."""


def publish_current(mode, interval, catalogue_cache=None):
    try:
        publish(mode, interval, catalogue_cache)
    except SampleClockError:
        # NTP can step the clock after poll_ct, especially during boot.
        # Retire only the presentation window. Never replay CT/PPE deltas
        # or join two different clock epochs in the next round.
        save('window.json', dict(coverage='unavailable', rows=[]))
        try:
            os.unlink('window.state')
        except FileNotFoundError:
            pass
        return 'skipped'
    return 'published'


def publish(mode, interval, catalogue_cache=None):
    status = read('conntrack.json', {})
    now = int(time.time())
    end = status.get('sampled_at')
    duration = status.get('interval_ms', 0)
    expiry = max(60, 3 * interval)
    tick = status.get('sample_mono_ms')
    if (status.get('available') is not True or type(tick) is not int or tick <= 0 or
            type(end) is not int or end < 0 or type(duration) is not int):
        raise ValueError('missing current conntrack scan')
    # sample_clock uses zero if the system clock cannot be read.
    if end == 0 or not 0 <= now - end < expiry:
        raise SampleClockError('conntrack scan outside clock window')
    with open('epoch') as stream:
        epoch = stream.readline().strip()
    if not epoch:
        raise ValueError('missing identity epoch')
    # Check the scan before changing either snapshot. Owners may change
    # during a retry, so the identity epoch alone cannot identify a scan.
    previous = read('window.state', {})
    last_tick = previous.get('tick', 0)
    last_end = previous.get('end', 0)
    if tick == last_tick and end == last_end:
        return
    current = owners()
    try:
        sample = ppe_sample()
    except (OSError, ValueError, KeyError, AttributeError):
        sample = None
    save_snapshot(end, tick, epoch, current, sample)
    if (last_end <= 0 or end <= last_end or duration <= 0 or duration > (2 * interval + 5) * 1000 or
            (not last_tick or tick - last_tick != duration) or
            abs(end - last_end - duration / 1000) > 2):
        save('window.json', dict(coverage='unavailable', rows=[]))
        return
    old = previous.pop('owners', {}) if previous.get('epoch') == epoch else {}
    if previous.get('paths') != 1:
        # r32 used False for any station absent from the Wi-Fi table.
        for item in old.values():
            if item and item[2] is False:
                item[2] = None
    partial = (status.get('lan6_missing') is True or status.get('closed_coverage') != 'complete' or
               status.get('counter_coverage') not in ('lifetime', 'empty') or
               any(status.get(k) for k in ('invalid_rows', 'unknown_baselines', 'counter_resets')))
    ledger = status.get('attribution')
    if ledger is not None:
        ledger = checked_attribution(ledger)
        partial |= ledger['unknown_bytes'] > 0
    proof = status.get('ct_sources', {})
    enabled = (isinstance(proof, dict) and type(proof.get('schema')) is int and proof['schema'] == 1 and
               proof.get('coverage') in ('observed', 'partial'))
    groups, omitted, expected = aggregate(current, old, enabled)
    del current, old
    catalogue, names = unifi.load() if catalogue_cache is None else unifi.load(cache=catalogue_cache)
    rows = []
    grouped = []
    for key, counts in groups:
        if len(rows) == LIMIT:
            combine(omitted, counts)
            continue
        hw, device, wifi, app, site, proto, evidence, transport = key
        grouped.append(counts)
        dpi, method = unifi.match(names, app)
        rows.append(dict(mac=hw, device=device, wifi=wifi, application=app, site=site,
                         dpi_id=dpi, dpi_match=method,
                         protocol=proto, evidence=evidence, up=counts[0], down=counts[1]))
        if enabled:
            rows[-1]['ip_protocol'] = transport
    if any(omitted):
        grouped.append(omitted)
        partial = True
        rows.append(dict(evidence='overflow', up=omitted[0], down=omitted[1]))
    totals = {k: sum(row[k] for row in rows) for k in ('up', 'down')}
    # Compare against the input ledger before grouping, including overflow.
    if totals != expected or max(totals.values()) >= 2**53:
        raise ValueError('window byte mismatch')
    # Wall times are whole seconds. Subtracting a monotonic duration from
    # a rounded end creates overlaps or gaps between consecutive scans.
    obj = dict(schema=1, id=os.urandom(12).hex(), source='conntrack', mode=mode, dpi_catalogue=catalogue,
               start=last_end, end=end, interval_ms=duration, sample_mono_ms=tick,
               expires=end + expiry, rows=rows,
               coverage='limited' if partial else 'observed', **totals)
    if ledger is not None:
        if totals['up'] + totals['down'] > ledger['client_bytes']:
            raise ValueError('gateway exceeds CT clients')
        obj['attribution'] = ledger
    try:
        obj['ppe'] = ppe_interval(previous.get('ppe'), sample, tick, last_tick)
    except (KeyError, TypeError, ValueError):
        obj['ppe'] = dict(coverage='unavailable')
    if obj['ppe']['coverage'] not in ('software_epochs', 'unavailable'):
        obj['coverage'] = 'limited'
    # Keep the gateway subset distinct from the all-CT original/reply view.
    # Never use a global PPE snapshot or a missing source as a client credit.
    if enabled:
        sums = [sum(column) for column in zip(*grouped)] if grouped else [0]*6
        # A damaged companion cannot prove more bytes than the whole
        # CT cut for either source. Leave the principal ledger intact.
        try:
            check_source_totals(proof, ledger, sums)
        except (TypeError, KeyError, ValueError):
            for values in grouped + [sums]:
                values[2:] = [0] * 4
            proof = dict(coverage='partial')
        for row, values in zip(rows, grouped):
            row['ct_sources'] = sources(values)
        obj['ct_sources'] = dict(schema=1, coverage='partial' if
            proof['coverage'] == 'partial' or sum(sums[:2]) != sum(sums[2:]) else 'observed',
            **sources(sums))
    elif 'ct_sources' in status:
        obj['ct_sources'] = dict(schema=1, coverage='unavailable')
    # Bound the UTF-8/JSON payload for rpcd without dropping any bytes.
    while True:
        payload = json.dumps(obj, separators=(',', ':'))
        if len(payload) <= 55000:
            break
        del payload
        if not rows or (len(rows) == 1 and rows[0]['evidence'] == 'overflow'):
            raise ValueError('window metadata exceeds rpcd budget')
        if rows[-1]['evidence'] != 'overflow':
            rows.append(dict(evidence='overflow', up=0, down=0))
            grouped.append([0] * 6)
        combine(grouped[-1], grouped.pop(-2))
        if enabled:
            rows[-1]['ct_sources'] = sources(grouped[-1])
        extra = rows.pop(-2)
        rows[-1]['up'] += extra['up']
        rows[-1]['down'] += extra['down']
        obj['coverage'] = 'limited'
    save_encoded('window.json', payload)


def reference_groups(resolve, enabled):
    groups = {}
    omitted = [0] * 6
    expected = None
    with open('window.tsv') as stream:
        for i, line in enumerate(stream):
            if expected is not None or not line.endswith('\n'):
                raise ValueError('invalid window boundary')
            if line.startswith('#totals\t'):
                _, up, down = line.rstrip('\n').split('\t')
                if not up.isdecimal() or not down.isdecimal():
                    raise ValueError('invalid totals')
                expected = dict(up=int(up), down=int(down))
                continue
            if i > 2048 or len(line) > 1024:
                raise ValueError('invalid attribution snapshot')
            ip, proto, kind, label, site, evidence, up, down, *tags = line.rstrip('\n').split('\t')
            if not up.isdecimal() or not down.isdecimal():
                raise ValueError('invalid delta')
            values = [int(up), int(down)]
            values.extend(credits(tags if enabled else [], *values))
            if kind == 'overflow':
                combine(omitted, values)
                continue
            hw, device, wifi = resolve(ip)
            app = label[:96] if kind == 'app' and hw else None
            if not hw:
                site, evidence = '', 'unconfirmed'
            site = hostname(site) if site else None
            protocol = label[:48] if kind == 'transport' else proto.upper()
            transport = proto if enabled and proto in ('tcp', 'udp', 'icmp', 'icmpv6', 'sctp', 'gre', 'udplite', 'dccp') else None
            key = hw, device, wifi, app, site, protocol, evidence, transport
            combine(groups.setdefault(key, [0] * 6), values)
    return sorted(groups.items(), key=lambda item: -sum(item[1][:2])), omitted, expected


def path_totals(data, now, mono):
    """Return only a fresh, reconciled client-gateway cut, without identities."""
    def count(value):
        return type(value) is int and 0 <= value < 2**53

    fields = ('start', 'end', 'expires', 'interval_ms', 'sample_mono_ms', 'up', 'down')
    if (not all(count(data[key]) for key in fields) or
            type(data['schema']) is not int or data['schema'] != 1 or
            data['source'] != 'conntrack' or data['coverage'] not in ('observed', 'limited')):
        raise ValueError('invalid window')
    start, end, expires, duration, tick, up, down = (data[k] for k in fields)
    # Like getWindow, require both clocks. Only export the remaining lifetime.
    remaining = min((expires - now)*1000, (expires - end)*1000 - (mono - tick))
    if (not 0 < start < end <= now or not 0 < tick <= mono or not duration or
            abs((end-start)*1000-duration) > 2000 or remaining <= 0 or not count(up+down)):
        raise ValueError('stale window')
    proof = data['ct_sources']
    rows = data['rows']
    if (type(proof['schema']) is not int or proof['schema'] != 1 or
            proof['coverage'] not in ('observed', 'partial') or
            not isinstance(rows, list) or len(rows) > LIMIT+1):
        raise ValueError('no source proof')
    result = dict(schema=1, coverage=proof['coverage'], end=end, interval_ms=duration,
                  remaining_ms=remaining, up=up, down=down)
    if 'attribution' in data:
        ledger = checked_attribution(data['attribution'])
        if up + down > ledger['client_bytes']:
            raise ValueError('gateway exceeds CT clients')
        if ledger['unknown_bytes']:
            result['coverage'] = 'partial'
    if data['coverage'] == 'limited':
        result['coverage'] = 'partial'
    for direction in ('up', 'down'):
        sums = dict.fromkeys(('software', 'ppe_written', 'unknown'), 0)
        for row in rows:
            values = row['ct_sources'][direction]
            if (not count(row[direction]) or not all(count(values[key]) for key in sums) or
                    sum(values[key] for key in sums) != row[direction]):
                raise ValueError('invalid row')
            for key in sums:
                sums[key] += values[key]
        if (sum(sums.values()) != data[direction] or
                any(not count(proof[direction][k]) or proof[direction][k] != sums[k] for k in sums) or
                (proof['coverage'] == 'observed' and sums['unknown'])):
            raise ValueError('source mismatch')
        result[direction + '_sources'] = sums
    return result


def read_path_totals(directory):
    try:
        with open(os.path.join(directory, 'window.json'), 'rb') as stream:
            raw = stream.read(56001)
        if len(raw) <= 56000:
            return path_totals(json.loads(raw), int(time.time()),
                               time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000000)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return dict(coverage='unavailable')


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[2:] == ['--path-totals']:
        print(json.dumps(read_path_totals(sys.argv[1]), separators=(',', ':')))
    else:
        os.chdir(sys.argv[1])
        publish_current(sys.argv[2], int(sys.argv[3]))
