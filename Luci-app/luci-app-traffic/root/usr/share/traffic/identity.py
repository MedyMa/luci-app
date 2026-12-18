# SPDX-License-Identifier: Apache-2.0
"""Optional per-round enrichment. Never owns a byte counter."""
import base64
import datetime
import errno
import fcntl
import glob
import ipaddress
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from observations import address, dns, hostname, save


def read(path, default=None):
    try:
        with open(path) as stream:
            return json.load(stream)
    except (OSError, ValueError, RecursionError):
        return default


def write(path, rows):
    with open(path + '.new', 'w') as stream:
        for row in rows:
            stream.write('\t'.join(map(str, row)) + '\n')
    os.replace(path + '.new', path)


def command(*args):
    try:
        return subprocess.check_output(args, timeout=.25, stderr=subprocess.DEVNULL).decode('utf-8', 'replace')
    except (subprocess.SubprocessError, OSError):
        return ''


def mac(value):
    value = value.lower()
    if (re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', value) and
            value != '00:00:00:00:00:00' and not int(value[:2], 16) & 1):
        return value
    raise ValueError('MAC')


def lines(path):
    try:
        with open(path, errors='replace') as stream:
            for i, line in enumerate(stream):
                if i >= 8192:
                    break
                yield line.split()
    except OSError:
        pass


def add(mapping, key, value):
    mapping[key] = value if mapping.get(key, value) == value else None


def wired_paths(dev, clients):
    # A missing STA alone never proves Ethernet. Require a dynamic FDB
    # entry on a single live physical bridge member. Do not follow tunnels.
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', dev):
        return {}
    try:
        rows = json.loads(command('bridge', '-j', 'fdb', 'show', 'br', dev))
    except ValueError:
        return {}
    if not isinstance(rows, list) or len(rows) > 8192:
        return {}
    found = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        hw = row.get('mac')
        if not isinstance(hw, str) or hw.lower() not in clients:
            continue
        flags = row.get('flags', [])
        if (not isinstance(flags, list) or 'self' in flags or 'local' in flags or
                row.get('master') != dev or row.get('state', '') not in ('', 'dynamic', 'reachable')):
            continue
        port = row.get('ifname') or row.get('dev')
        if isinstance(port, str):
            add(found, hw.lower(), port)
    result = {}
    for port in set(found.values()):
        if not port or not re.fullmatch(r'(?:eth|lan|sfp)[0-9]+', port):
            continue
        base = '/sys/class/net/' + port
        try:
            if (not os.path.isdir('/sys/class/net/' + dev + '/brif/' + port) or
                    not os.path.exists(base + '/device') or os.path.exists(base + '/phy80211')):
                continue
            with open(base + '/carrier') as link:
                if link.read().strip() != '1':
                    continue
        except OSError:
            continue
        result[port] = True
    return {hw: port for hw, port in found.items() if port in result}


def affiliates(dev, now, stations):
    report = read('/var/run/be14-ucg-report.json')
    if not isinstance(report, dict) or type(report.get('at')) is not int or not 0 <= now - report['at'] <= 15:
        return {}
    rows = report.get('affiliations')
    if not isinstance(rows, list) or len(rows) > 512:
        return {}
    result = {}
    for row in rows:
        try:
            bridge, link, owner = row
            if bridge == dev and mac(link) in stations:
                add(result, mac(link), mac(owner))
        except (ValueError, AttributeError, TypeError):
            return {}
    # Do not follow chains, ambiguous links or unrelated APs.
    return {link: owner for link, owner in result.items()
            if owner and result.get(owner, owner) == owner}


def devices(dev, now):
    current, leases, names, aliases = {}, {}, {}, {}
    # UCI static hosts are metadata only. Never contact a DNS server.
    static = {}
    for line in command('uci', '-q', 'show', 'dhcp').splitlines():
        match = re.fullmatch(r"dhcp\.([^.=]+)\.(name|mac)=(.*)", line)
        if match:
            section, key, value = match.groups()
            static.setdefault(section, {})[key] = value.replace("'", "")
    for item in static.values():
        for hw in item.get('mac', '').split():
            try:
                if item.get('name'):
                    add(names, mac(hw), item['name'])
            except ValueError:
                continue
    configured = dict(names)
    names.clear()
    for row in lines(os.getenv('TRAFFIC_ARPFILE', '/proc/net/arp')):
        try:
            if row[5] == dev and int(row[2], 0) & 2:
                add(current, address(row[0]), mac(row[3]))
        except (IndexError, ValueError):
            continue
    for line in command('ip', '-6', 'neigh', 'show', 'dev', dev).splitlines():
        row = line.split()
        try:
            if 'lladdr' in row and not {'FAILED', 'INCOMPLETE', 'NOARP'}.intersection(row):
                add(current, address(row[0]), mac(row[row.index('lladdr')+1]))
        except (IndexError, ValueError):
            continue
    for row in lines(os.getenv('TRAFFIC_LEASES', '/tmp/dhcp.leases')):
        try:
            if len(row) < 4 or (int(row[0]) and int(row[0]) <= now):
                continue
            ip, hw = address(row[2]), mac(row[1])
            if current.get(ip, hw) != hw:
                continue
            add(leases, ip, hw)
            if row[3] != '*':
                add(names, hw, row[3])
        except ValueError:
            continue
    # Explicit MAC names take precedence over client-supplied strings.
    for row in lines('/etc/traffic/clients.tsv'):
        try:
            if len(row) >= 2:
                add(aliases, mac(row[0]), ' '.join(row[1:]))
        except ValueError:
            continue
    for ip, hw in leases.items():
        current.setdefault(ip, hw)
    stations = set()
    local_stations = set()
    if current:
        def info(method, request):
            try:
                obj = json.loads(command('ubus', 'call', 'iwinfo', method, json.dumps(request)))
                return obj if isinstance(obj, dict) else {}
            except ValueError:
                return {}
        interfaces = info('devices', {}).get('devices')
        for devname in interfaces[:8] if isinstance(interfaces, list) else []:
            if not isinstance(devname, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', devname):
                continue
            local = os.path.isdir('/sys/class/net/' + dev + '/brif/' + devname)
            rows = info('assoclist', {'device': devname}).get('results')
            for row in rows if isinstance(rows, list) else []:
                try:
                    station = mac(row['mac'])
                    stations.add(station)
                    if local:
                        local_stations.add(station)
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
    wired = wired_paths(dev, set(current.values())) if current else {}
    links = affiliates(dev, now, local_stations)
    local_stations.update(links.values())
    result = {}
    for ip, hw in current.items():
        if not hw:
            continue
        # Only one positive source can assign a path. Unknown is not wired.
        path = '?'
        owner = links.get(hw, hw)
        if hw in local_stations and hw not in wired and owner not in wired:
            path = '1'
        elif hw in wired and hw not in stations and hw not in local_stations:
            path = '0'
        else:
            owner = hw
        # Keep the original neighbour for session accounting. An expiring
        # MLD proof must not look like DHCP address reuse.
        name = aliases.get(hw) or configured.get(hw) or names.get(hw) or ('Wi-Fi ' + hw if path == '1' else hw)
        result[ip] = (hw, re.sub(r'[^\w .:@+-]', '_', name[:64]), path, owner)
    return result


def tail(path, cursor):
    # One bounded window per source. Never block on a FIFO or treat a
    # partially written final record as complete.
    if not path:
        return [], {}, False
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return [], {}, False
            end = st.st_size
            key = [path, st.st_dev, st.st_ino]
            start = cursor.get('offset', 0) if cursor.get('key') == key else 0
            if start > end:
                start = 0
            if start:
                f.seek(max(0, start - 32))
                if f.read(min(32, start)).hex() != cursor.get('last'):
                    start = 0
            f.seek(max(start, end - 524288))
            if f.tell() != start:
                f.readline(end - f.tell())
            raw = f.read(max(0, end - f.tell()))
            beyond = len(raw) - raw.rfind(b'\n') - 1
            offset = end - beyond
            f.seek(max(0, offset - 32))
            last = f.read(min(offset, 32)).hex()
            return (raw[:len(raw)-beyond].decode('utf-8', 'replace').splitlines()[-4096:],
                    dict(key=key, offset=offset, last=last), True)
    except OSError:
        return [], {}, False


def adguard(records, now):
    for line in records:
        try:
            if len(line) > 65536:
                continue
            row = json.loads(line)
            timestamp = row.get('T')
            when = datetime.datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp() if timestamp else now
            if when > now + 2 or when < now - 600:
                continue
            if not isinstance(row.get('IP'), str) or not isinstance(row.get('QH'), str):
                continue
            source = address(row['IP'])
            question, answers = dns(base64.b64decode(row['Answer'], validate=True), True)
            if hostname(row['QH']) == question[1]:
                for dest, ttl in answers:
                    yield source, question[1], dest, min(when, now) + ttl
        except (AttributeError, KeyError, ValueError, TypeError, IndexError, struct.error,
                OverflowError, OSError, RecursionError):
            continue


def dnsmasq(records, now):
    clients = {}
    for line in records:
        if len(line) > 4096:
            continue
        fields = line.lower().split()
        for i, value in enumerate(fields):
            if value not in ('query[a]', 'query[aaaa]', 'cached', 'reply'):
                continue
            try:
                name = hostname(fields[i+1])
                prefix = tuple(fields[i-2:i]) if i >= 2 and fields[i-2].isdigit() and '/' in fields[i-1] else ()
                if fields[i+2] == 'from' and value.startswith('query'):
                    src = address(fields[i+3])
                    add(clients, (prefix, name, 4 if value == 'query[a]' else 6), src)
                elif fields[i+2] == 'is' and value in ('cached', 'reply'):
                    dest = address(fields[i+3])
                    client = clients.get((prefix, name, 6 if ':' in dest else 4))
                    if client:
                        yield client, name, dest, now + 60
            except (ValueError, IndexError):
                pass
            break


# Same network-order tuple and rule ABI as mtk_npu/mirror-abi.h. Use
# protocol labels only, never infer an application from a well-known port.
RULES = [(v, proto, port, label) for v in (4, 6) for proto, port, label in
         ((6, 443, 'SSL/TLS'), (17, 443, 'QUIC'), (6, 80, 'HTTP'), (17, 53, 'DNS'))]


def load_safe(load):
    try:
        cores = load['cores']
        if not isinstance(cores, dict) or set(cores) != {'Core'+i for i in '0123M'}:
            return False
        values = list(cores.values())
        return (load['available'] is True and load['coverage'] == 'complete' and
                load['unit'] == 'mean_core_busy_percent' and
                type(load['core_count']) is int and load['core_count'] == 5 and
                all(type(x) is int and 0 <= x <= 100000 for x in values) and
                type(load['percent_milli']) is int and
                load['percent_milli'] == (max(1, sum(values)//5) if sum(values) else 0) and
                load['percent_milli'] < 95000 and cores['Core0'] < 95000)
    except (KeyError, TypeError):
        return False


def ready():
    # The full TOPS snapshot is demand-driven by LuCI. Check the MCU and
    # a current five-core sample here without waking its tunnel diagnostics.
    nodes = glob.glob('/sys/bus/platform/drivers/mediatek,npu/*/npu/mcu/state')
    if len(nodes) != 1:
        return False
    state = read(nodes[0])
    if not (isinstance(state, dict) and state.get('schema') == 1 and
            state.get('firmware_ready') is True and state.get('mcu_alive') is True):
        return False
    try:
        load = json.loads(command('/usr/bin/mtk-npu-usage'))
    except (ValueError, RecursionError):
        return False
    return (isinstance(load, dict) and type(load.get('schema')) is int and
            load['schema'] == 1 and load_safe(load))


RULE_BANK = b''.join(struct.pack('!BBBBHH16x', v, 0, p, 0, port, port)
                     for v, p, port, _ in RULES)
RULE_IDS = {r[:3]: i for i, r in enumerate(RULES, 1)}


def assist(device, batch, deadline):
    # Small windows keep the v5 tuple cache. Larger windows share the v6
    # reducer with DPDK, with one source slot per address in this batch.
    # Check every counter and match before accepting any protocol label.
    wide = len(batch) > 8
    payload = bytearray(2116 if wide else 520)
    struct.pack_into('<I', payload, 0, len(batch))
    start = 4 if wide else 8
    payload[start:start + 192] = RULE_BANK
    clients, sums, hits = {}, [0] * 43, bytearray(32)
    for i, (_, src, dst, sp, dp, proto, size) in enumerate(batch):
        hits[i] = RULE_IDS[src.version, proto, dp]
        offset = start + 192 + i * (48 if wide else 40)
        struct.pack_into('!BBHH16s16s', payload, offset, src.version, proto, sp, dp,
                         src.packed, dst.packed)
        if wide:
            slot = clients.setdefault(src, len(clients))
            payload[offset + 38] = slot
            struct.pack_into('<Q', payload, offset + 40, size)
            sums[slot] += size
            sums[32 + (proto == 17)] += size
            sums[34 + hits[i]] += size
    if time.monotonic() >= deadline:
        return []
    if wide:
        try:
            rc = fcntl.ioctl(device, 0xc8445274, payload, True)
        except OSError as exc:
            # Older drivers reject the command before touching the mailbox.
            if exc.errno == errno.ENOTTY:
                return assist(device, batch[:8], deadline)
            raise
        best = max(range(32), key=sums.__getitem__)
        expected = struct.pack('<43QI32s4x', *sums, best, hits)
        if rc or payload[1732:] != expected:
            raise ValueError('CX0 accounting mismatch')
        matches = payload[2080:2080+len(batch)]
    else:
        rc = fcntl.ioctl(device, 0xc2085273, payload)
        count, result = struct.unpack_from('<II', payload)
        expected = sum(hit << (4*i) for i, hit in enumerate(hits[:len(batch)]))
        if rc or count != len(batch) or result != expected:
            raise ValueError('CX0 mismatch')
        matches = [(result >> (4*i)) & 15 for i in range(count)]
    return [(row[0], RULES[hit - 1][3]) for row, hit in zip(batch, matches)]


def cx0(directory):
    if os.path.exists(directory+'/cx0.fault') or not os.path.exists('/proc/npu/mirror'):
        return []
    batch = []
    try:
        with open(directory+'/flow.delta') as flows:
            for i, row in enumerate(flows):
                if i >= 1024:
                    break
                key, up, down = row.rstrip('\n').split('\t')
                family, proto, src, sp, dst, dp = key.split('|')[:6]
                if proto not in ('tcp', 'udp') or dp not in ('443', '80', '53'):
                    continue
                src, dst = ipaddress.ip_address(src), ipaddress.ip_address(dst)
                proto = 6 if proto == 'tcp' else 17
                sp, dp = int(sp), int(dp)
                if (src.version != dst.version or family != 'ipv' + str(src.version) or
                        (src.version, proto, dp) not in RULE_IDS or not 0 <= sp <= 65535 or
                        not up.isdecimal() or not down.isdecimal()):
                    continue
                size = int(up) + int(down)
                if not 0 < size < 1 << 48:
                    continue
                batch.append((key, src, dst, sp, dp, proto, size))
                if len(batch) == 32:
                    break
        deadline = time.monotonic() + 5
        if batch and ready():
            with open('/proc/npu/mirror', 'rb', buffering=0) as device:
                try:
                    return assist(device, batch, deadline)
                except ValueError:
                    save(directory+'/cx0.fault', int(time.time()))
    except (OSError, ValueError, struct.error):
        pass
    return []


def scope_hosts(directory, rows, state, now):
    # A passive TCP hint survives for up to 120 s. Its expiry identifies the
    # observation, including a new ClientHello on a reused port. Bind once
    # to a unique CT lifetime, even if its final record later disappears.
    previous = state.get('host_ids', {})
    saved = {k: v for k, v in previous.items() if now < v[0] <= now + 120}
    state['host_ids'] = saved
    pending = {}
    for src, host, dst, until, sp, dp in rows:
        if not sp:
            yield src, host, dst, sp, dp
            continue
        key = (src, dst, str(sp), str(dp))
        pending[key] = (host, until)
    if not pending:
        return
    ids = {}
    try:
        with open(directory + '/flow.delta') as stream:
            for line in stream:
                fields = line.partition('\t')[0].split('|')
                if len(fields) not in (7, 8) or fields[1] != 'tcp' or fields[6] != 'z:0':
                    continue
                src, dst = fields[2], fields[4]
                if ':' in src and (len(src) != 39 or len(dst) != 39):
                    try:
                        src, dst = address(src), address(dst)
                    except ValueError:
                        continue
                key = (src, dst, fields[3], fields[5])
                if key in pending:
                    ident = fields[7] if len(fields) == 8 else 'legacy'
                    add(ids, key, ident)
    except OSError:
        ids.clear()
    for key, (host, until) in pending.items():
        name = '|'.join(key)
        old = previous.get(name)
        if old and old[0] == until:
            ident = old[1]
        elif key in ids:
            # Two lifetimes with the same tuple in this scan are ambiguous.
            ident = ids[key]
        else:
            continue
        if name not in saved and len(saved) >= 8192:
            continue
        saved[name] = [until, ident]
        if ident:
            src, dst, sp, dp = key
            yield src, host, dst, sp, dp, ident


def enrich(directory, mode, dev, agh, log, limit):
    os.umask(0o077)
    now = time.time()
    path = directory + '/identity.json'
    state = read(path, {})
    if mode not in ('auto', 'adguard', 'independent'):
        mode = 'independent'
    scope = [mode, dev, agh, log]
    if not isinstance(state, dict):
        state = {}
    if state.get('scope') != scope:
        state = dict(scope=scope, token=os.urandom(16).hex(), clients=state.get('clients', {}))
    token = state['token']
    control = directory + '/observer.json'
    if read(control) != [dev, mode, token]:
        save(control, [dev, mode, token])
    clients = devices(dev, now)
    old = state.get('clients', {})
    # Keep previous owners through short gaps in neighbour visibility.
    old = {ip: item for ip, item in old.items() if now < item[1] <= now + 600}
    changed = {ip for ip in clients if ip in old and clients[ip][0] != old[ip][0]}
    old.update({ip: [item[0], now + 600] for ip, item in clients.items()})
    state['clients'] = dict(list(old.items())[-8192:])
    # A reused address cannot name all of the session's historical bytes.
    conflicts = set(read(directory+'/conflicts.json', []))
    if changed:
        conflicts.update(changed)
        save(directory+'/conflicts.json', sorted(conflicts)[-8192:])
    write(directory+'/devices.tsv', [(ip, *item[:3]) for ip, item in clients.items() if ip not in conflicts])
    # Session totals stay anonymous after IP reuse. The short window can
    # recover once two consecutive scans confirm the new owner.
    write(directory+'/window-devices.tsv', [
        (ip, owner, 'Wi-Fi ' + owner if hw != owner and name in (hw, 'Wi-Fi ' + hw) else name, path)
        for ip, (hw, name, path, owner) in clients.items()])
    hints = {(src, host, dest): until for src, host, dest, until in state.get('logs', [])
             if now < until <= now + 600 and src not in changed}
    sources = []
    for name, filename, parse in [('adguard', agh, adguard), ('dnsmasq', log, dnsmasq)]:
        if mode == 'independent' or (name == 'dnsmasq' and mode != 'auto'):
            continue
        records, cursor, present = tail(filename, state.get(name, {}))
        if present:
            sources.append(name)
        # Plain dnsmasq logs lack TTL. Start from the end on first sight,
        # retaining only fresh same-round request/answer pairs thereafter.
        if name == 'dnsmasq' and not state.get(name):
            records = []
        state[name] = cursor
        for src, host, dest, until in parse(records, now):
            if src not in changed:
                hints[src, host, dest] = until
    limit = min(50000, int(limit) or 50000)
    state['logs'] = sorted([(*k, t) for k, t in hints.items() if t > now],
                           key=lambda r: r[3])[-limit:]
    rows = [(*row, 0, 0) for row in state['logs']]
    snapshot = read(directory+'/observed.json')
    if snapshot and snapshot[0] == token and 0 <= now - snapshot[1] <= 4:
        sources.append('passive')
        rows.extend(row for row in snapshot[2] if now < row[3] <= now+600 and row[0] not in changed
                    and (row[4] or mode != 'adguard'))
    if changed:
        # Discard the old observer epoch when an address changes owner.
        state['token'] = os.urandom(16).hex()
        save(control, [dev, mode, state['token']])
    scoped = dict.fromkeys(scope_hosts(directory, rows, state, now))
    save(path, state)
    # Never share a previous mode or previous IP owner with lifetime pins.
    write(directory+'/epoch', [(state['token'],)])

    rules = cx0(directory)
    write(directory+'/cx0.tsv', rules)
    write(directory+'/dnsmap.tsv', scoped)
    print(json.dumps(dict(sources=sources, cx0=len(rules)), separators=(',', ':')))


if __name__ == '__main__':
    enrich(*sys.argv[1:])
