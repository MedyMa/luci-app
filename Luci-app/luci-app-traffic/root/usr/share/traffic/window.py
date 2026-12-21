# SPDX-License-Identifier: Apache-2.0
"""Bounded local view of the same deltas applied by classify()."""
import json
import os
import sys
import time

import unifi
from identity import address, hostname, mac, read, save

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


def publish(mode, interval):
    status = read('conntrack.json', {})
    now = int(time.time())
    end = status.get('sampled_at', 0)
    duration = status.get('interval_ms', 0)
    previous = read('window.state', {})
    expiry = max(60, 3 * interval)
    tick = status.get('sample_mono_ms')
    if (status.get('available') is not True or type(tick) is not int or tick <= 0 or
            type(end) is not int or type(duration) is not int or not 0 <= now - end < expiry):
        raise ValueError('missing current conntrack scan')
    with open('epoch') as stream:
        epoch = stream.readline().strip()
    if not epoch:
        raise ValueError('missing identity epoch')
    # Check the scan before changing either snapshot. Owners may change
    # during a retry, so the identity epoch alone cannot identify a scan.
    last_tick = previous.get('tick', 0)
    last_end = previous.get('end', 0)
    if tick == last_tick and end == last_end:
        return
    current = owners()
    save('window.state', dict(end=end, tick=tick, epoch=epoch, owners=current, paths=1))
    if (last_end <= 0 or end <= last_end or duration <= 0 or duration > (2 * interval + 5) * 1000 or
            (not last_tick or tick - last_tick != duration) or
            abs(end - last_end - duration / 1000) > 2):
        save('window.json', dict(coverage='unavailable', rows=[]))
        return
    old = previous.get('owners', {}) if previous.get('epoch') == epoch else {}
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
        fields = ('observed_bytes', 'client_bytes', 'router_bytes', 'unknown_bytes', 'unknown_orig', 'unknown_reply')
        if (not isinstance(ledger, dict) or
                any(type(ledger.get(k)) is not int or not 0 <= ledger[k] < 2**53 for k in fields) or
                ledger['observed_bytes'] != sum(ledger[k] for k in fields[1:4]) or
                ledger['unknown_bytes'] != ledger['unknown_orig'] + ledger['unknown_reply']):
            raise ValueError('invalid CT attribution')
        if ledger.get('coverage') != ('partial' if ledger['unknown_bytes'] else 'classified'):
            raise ValueError('inconsistent CT coverage')
        ledger = {k: ledger[k] for k in (*fields, 'coverage')}
        partial |= ledger['unknown_bytes'] > 0
    catalogue, names = unifi.load()
    groups = {}
    omitted = [0, 0]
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
            ip, proto, kind, label, site, evidence, up, down = line.rstrip('\n').split('\t')
            if not up.isdecimal() or not down.isdecimal():
                raise ValueError('invalid delta')
            if kind == 'overflow':
                omitted[0] += int(up)
                omitted[1] += int(down)
                continue
            owner = current.get(address(ip))
            prior = old.get(address(ip))
            confirmed = owner and prior and prior[0] == owner[0]
            hw, device, wifi = owner if confirmed else (None, None, None)
            if confirmed and prior[2] != wifi:
                wifi = None
            app = label[:96] if kind == 'app' and confirmed else None
            if not confirmed:
                site, evidence = '', 'unconfirmed'
            site = hostname(site) if site else None
            protocol = label[:48] if kind == 'transport' else proto.upper()
            key = hw, device, wifi, app, site, protocol, evidence
            counts = groups.setdefault(key, [0, 0])
            counts[0] += int(up)
            counts[1] += int(down)
    rows = []
    for key, counts in sorted(groups.items(), key=lambda item: -sum(item[1])):
        if len(rows) == LIMIT:
            omitted[0] += counts[0]
            omitted[1] += counts[1]
            continue
        hw, device, wifi, app, site, proto, evidence = key
        dpi, method = unifi.match(names, app)
        rows.append(dict(mac=hw, device=device, wifi=wifi, application=app, site=site,
                         dpi_id=dpi, dpi_match=method,
                         protocol=proto, evidence=evidence, up=counts[0], down=counts[1]))
    if any(omitted):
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
    # Bound the UTF-8/JSON payload for rpcd without dropping any bytes.
    while len(json.dumps(obj, separators=(',', ':'))) > 55000:
        if rows[-1]['evidence'] != 'overflow':
            rows.append(dict(evidence='overflow', up=0, down=0))
        extra = rows.pop(-2)
        rows[-1]['up'] += extra['up']
        rows[-1]['down'] += extra['down']
        obj['coverage'] = 'limited'
    save('window.json', obj)


if __name__ == '__main__':
    os.umask(0o077)
    os.chdir(sys.argv[1])
    publish(sys.argv[2], int(sys.argv[3]))
