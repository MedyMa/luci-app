# SPDX-License-Identifier: Apache-2.0
"""Optional per-round enrichment. Never owns a byte counter."""
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import glob
import ipaddress
from itertools import islice
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from observations import address, dns, hostname, mac, read, save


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


def affiliates(dev, by_port):
    helper = '/usr/sbin/mtwifi-links'
    if not by_port or not os.path.isfile(helper) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,14}', dev):
        return {}
    base = '/sys/class/net/' + dev
    try:
        with open(base + '/bridge/vlan_filtering') as mode:
            if mode.read().strip() != '0':
                return {}
        rows = json.loads(command(helper))
        if not isinstance(rows, list) or len(rows) > 544:
            return {}
        result, aps = {}, {}
        for row in rows:
            if not isinstance(row, list) or len(row) != 4:
                return {}
            port, bssid, link, owner = row
            if port not in by_port or not re.fullmatch(r'ra[ix]?[0-9]{1,2}', port):
                continue
            if port not in aps:
                if not os.path.isdir(base + '/brif/' + port):
                    continue
                with open('/sys/class/net/' + port + '/address') as addr:
                    aps[port] = mac(addr.read().strip())
            link = mac(link)
            if mac(bssid) == aps[port] and link in by_port[port]:
                add(result, link, mac(owner))
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    # Follow only one unambiguous hop within this bridge.
    return {link: owner for link, owner in result.items()
            if owner and result.get(owner, owner) == owner}


def tagged_scope(key):
    if not key:
        return None
    try:
        bridge, vid, index, gateway, policy, prefix = key.split(':', 5)
        if not re.fullmatch('[a-zA-Z][a-zA-Z0-9_-]{0,14}', bridge):
            return None
        base = '/sys/class/net/' + bridge
        ports = tuple(port for port in ('ra0', 'rai0', 'rax0')
                      if os.path.isdir(base + '/brif/' + port))
        with open(base + '/ifindex') as i, open(base + '/ifalias') as alias:
            if (not ports or i.read().strip() != index or alias.read().strip() != 'vlan-bridge:' + vid
                    or not os.path.isdir(base + '/brif/br-wan.' + vid)):
                return None
        subnet = ipaddress.IPv4Interface(gateway + '/24')
        v6 = None if prefix == '-' else ipaddress.IPv6Network(prefix, strict=False)
        run = '/var/run/vlan-bridge'
        if os.path.exists(run + '.changing') or os.path.exists(run + '.stopped'):
            return None
        with open(run + '.policy') as stream:
            fields = stream.read(512).split()
        if fields[1:4] != [bridge, vid, index]:
            return None
        if policy == '0' or os.path.exists(run + '.scope'):
            with open(run + '.scope') as stream:
                if stream.read(512).split() != [bridge, vid, index, gateway, prefix, policy]:
                    return None
        if policy == '1':
            if len(fields) != 10 or fields[5] != gateway or fields[9] != prefix:
                return None
        elif policy != '0' or fields[4:] != ['bridge']:
            return None
        return bridge, vid, index, subnet, ports, v6, key, tuple(fields)
    except (ValueError, OSError):
        return None


def tagged_address(scope, ip):
    if not scope:
        return False
    addr = ipaddress.ip_address(ip)
    if addr.version == 6:
        return addr.packed[0] >> 5 == 1 and (scope[5] is None or addr in scope[5])
    net = scope[3].network
    return addr in net and addr not in (net.network_address, net.broadcast_address, scope[3].ip)


def bridge_neighbours(scope, claims):
    # nft updates bounded pairs in kernel space. Read both directions in
    # one snapshot. A second claimant vetoes even a two-way observation.
    try:
        raw = json.loads(command('nft', '-jn', 'list', 'table', 'bridge', 'vlan_bridge'))
        sides = {name + '_' + scope[2]: set() for name in
                 ('uplink', 'downlink', 'uplink6', 'downlink6')}
        for row in raw['nftables']:
            entry = row.get('set', {})
            name = entry.get('name')
            if name not in sides:
                continue
            if (entry.get('family') != 'bridge' or entry.get('table') != 'vlan_bridge'
                    or entry.get('timeout') != 60 or len(entry.get('elem', ())) > 512):
                return {}
            for item in entry.get('elem', ()):
                elem = item['elem']
                if type(elem.get('expires')) is not int or not 0 < elem['expires'] <= 60:
                    continue
                hw, ip = elem['val']['concat']
                try:
                    hw, ip = mac(hw), address(ip)
                except ValueError:
                    continue
                if (':' in ip) != ('6_' in name) or not tagged_address(scope, ip):
                    continue
                add(claims, ip, hw)
                sides[name].add((ip, hw))
        up, down, up6, down6 = sides.values()
        return {ip: hw for ip, hw in ((up & down) | (up6 & down6)) if claims[ip]}
    except (ValueError, AttributeError, TypeError, KeyError, RecursionError):
        return {}


def continuous_owners(directory, state, learned, claims):
    # This never creates a new owner. Keep a proven station only through
    # adjacent HW windows with the same CT generation and live association.
    import traffic_native
    prior = state.pop('offloaded', {})
    info = read(directory + '/conntrack.json', {})
    tick, elapsed = info.get('sample_mono_ms'), info.get('interval_ms')
    if type(tick) is not int or type(elapsed) is not int or not 0 < elapsed <= 60000:
        return {}
    if prior.get('tick') != tick - elapsed:
        prior = {}
    saved = prior.get('peers', {})
    ids = traffic_native.hw_ids(directory, tick, learned.keys() | saved.keys())
    for ip, (hw, lifetime) in saved.items():
        if (ip not in learned and claims.get(ip, hw) == hw and ids.get(ip) == lifetime):
            learned[ip] = hw
    state['offloaded'] = dict(tick=tick, peers={})
    return ids


def devices(dev, now, neighbours=None, dump='', tagged=None, hosts6=None, continuity=None):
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
    vlan = tagged[0] if tagged else None
    claims = {}
    learned = bridge_neighbours(tagged, claims) if tagged else {}
    configured = dict(names)
    names.clear()
    for row in lines(os.getenv('TRAFFIC_ARPFILE', '/proc/net/arp')):
        try:
            if int(row[2], 0) & 2 and row[5] in (dev, vlan):
                ip, hw = address(row[0]), mac(row[3])
                if row[5] == dev:
                    add(current, ip, hw)
                elif tagged_address(tagged, ip):
                    add(learned, ip, hw)
        except (IndexError, ValueError):
            continue
    shared = dump.startswith('dump:')
    ndp = dump[5:] if shared else command('ip', '-6', 'neigh', 'show')
    for line in ndp.splitlines():
        row = line.split()
        if len(row) < 5 or row[1] != 'dev' or row[2] not in (dev, vlan):
            continue
        try:
            if 'lladdr' in row and not {'FAILED', 'INCOMPLETE', 'NOARP'}.intersection(row):
                ip, hw = address(row[0]), mac(row[row.index('lladdr')+1])
                if row[2] == dev:
                    add(current, ip, hw)
                elif tagged_address(tagged, ip):
                    add(learned, ip, hw)
        except (IndexError, ValueError):
            continue
    if neighbours is not None:
        # DHCP alone may be stale. Only actual ARP and NDP observations on
        # this bridge can connect a query to a different address family.
        neighbours.update((ip, hw) for ip, hw in current.items() if hw)
    for row in lines(os.getenv('TRAFFIC_LEASES', '/tmp/dhcp.leases')):
        try:
            if len(row) < 4 or (int(row[0]) and int(row[0]) <= now):
                continue
            ip, hw = address(row[2]), mac(row[1])
            if (tagged and ipaddress.ip_address(ip) in tagged[3].network) or current.get(ip, hw) != hw:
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
    by_port = {}
    tagged_ports = {}
    ids = {}
    if tagged and continuity:
        directory, state = continuity
        ids = continuous_owners(directory, state, learned, claims)
    if current or learned:
        def info(method, request):
            try:
                obj = json.loads(command('ubus', 'call', 'iwinfo', method, json.dumps(request)))
                return obj if isinstance(obj, dict) else {}
            except ValueError:
                return {}
        interfaces = info('devices', {}).get('devices')
        # Include the live ports even if iwinfo omits a private-driver
        # VIF from its enumeration. Query each device at most once.
        devices_seen = list(tagged[4]) if tagged else []
        for name in interfaces[:8] if isinstance(interfaces, list) else []:
            if name not in devices_seen:
                devices_seen.append(name)
        for devname in devices_seen:
            if not isinstance(devname, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', devname):
                continue
            local = os.path.isdir('/sys/class/net/' + dev + '/brif/' + devname)
            rows = info('assoclist', {'device': devname}).get('results')
            for row in rows if isinstance(rows, list) else []:
                try:
                    station = mac(row['mac'])
                    stations.add(station)
                    if tagged and devname in tagged[4]:
                        tagged_ports.setdefault(devname, set()).add(station)
                    if local:
                        local_stations.add(station)
                        by_port.setdefault(devname, set()).add(station)
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
    wired = wired_paths(dev, set(current.values())) if current else {}
    links = affiliates(dev, by_port)
    local_stations.update(links.values())
    if tagged_ports and tagged_scope(tagged[6]) == tagged:
        group = affiliates(vlan, tagged_ports)
        active = set().union(*tagged_ports.values(), group.values())
        ambiguous = active & (local_stations | wired.keys())
        # A LAN lease and its old ARP entry can both outlive a move.
        # Do not label them with the station's new radio or carry DNS
        # hints from its old segment into the tagged connection.
        for ip, hw in list(current.items()):
            if hw in active and hw not in ambiguous and ip not in learned:
                del current[ip]
                if neighbours is not None:
                    neighbours.pop(ip, None)
        for ip, hw in learned.items():
            if (not hw or hw not in active or hw in ambiguous or group.get(hw) in ambiguous
                    or claims.get(ip, hw) != hw):
                continue
            add(current, ip, hw)
            if current[ip] and neighbours is not None:
                neighbours[ip] = hw
                if ip in ids:
                    state['offloaded']['peers'][ip] = [hw, ids[ip]]
                if hosts6 is not None and ':' in ip:
                    hosts6.append(ip + '/128')
            elif not current[ip] and neighbours is not None:
                neighbours.pop(ip, None)
        local_stations.update(active - ambiguous)
        links.update((k, v) for k, v in group.items() if k not in ambiguous and v not in ambiguous)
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


def tail(path, cursor, *, binary=False):
    # One bounded window per source. Never block on a FIFO or treat a
    # partially written final record as complete.
    if not path:
        return [], {}, False
    try:
        # Let FileIO own the descriptor even if wrapping a directory fails.
        with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as f:
            st = os.fstat(f.fileno())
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
            raw = raw[:len(raw)-beyond]
            records = raw if binary else raw.decode('utf-8', 'replace').splitlines()[-4096:]
            return records, dict(key=key, offset=offset, last=last), True
    except OSError:
        return [], {}, False


def adguard(records, now):
    if not records:
        return
    import base64
    import datetime
    import traffic_native

    native = traffic_native.adguard_reader()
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
            data = base64.b64decode(row['Answer'], validate=True)
            at = min(when, now)
            if native:
                parsed = native(data, row['IP'], row['QH'])
                if parsed is not None:
                    for record in parsed:
                        source, name, dest, ttl = record.split('\t')
                        yield source, name, dest, at + int(ttl)
                    continue
            source = address(row['IP'])
            question, answers = dns(data, True)
            if hostname(row['QH']) == question[1]:
                for dest, ttl in answers:
                    yield source, question[1], dest, at + ttl
        except (AttributeError, KeyError, ValueError, TypeError, IndexError, struct.error,
                OverflowError, OSError, RecursionError):
            continue


def dnsmasq(records, now):
    if isinstance(records, bytes):
        if not records:
            return
        import traffic_native
        parsed = traffic_native.dnsmasq(records)
        if parsed is not None:
            for record in parsed:
                source, name, dest = record.split('\t')
                yield source, name, dest, now + 60
            return
        records = records.decode('utf-8', 'replace').splitlines()[-4096:]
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
                max(values) < 95000)
    except (KeyError, TypeError):
        return False


def ready(directory=None):
    # The full TOPS snapshot is demand-driven by LuCI. Check the MCU and
    # a current five-core sample here without waking its tunnel diagnostics.
    nodes = glob.glob('/sys/bus/platform/drivers/mediatek,npu/*/npu/mcu/state')
    if len(nodes) != 1:
        return False
    state = read(nodes[0])
    if not (isinstance(state, dict) and type(state.get('schema')) is int and
            state['schema'] == 1 and state.get('firmware_ready') is True and
            state.get('mcu_alive') is True):
        return False
    try:
        load = json.loads(command('/usr/bin/mtk-npu-usage'))
    except (ValueError, RecursionError):
        return False
    if not (isinstance(load, dict) and type(load.get('schema')) is int and
            load['schema'] == 1):
        return False
    valid = load_safe(load)
    if directory is None:
        return valid
    # One launcher holds cx0.lock. A process restart or a missing sample
    # cannot lose the 95% stop until all five cores are below 90%.
    latch = directory + '/cx0.cooling'
    if not valid:
        with open(latch, 'a'):
            pass
        return False
    if present(latch):
        if max(load['cores'].values()) >= 90000:
            return False
        os.unlink(latch)
    return True


RULE_BANK = b''.join(struct.pack('!BBBBHH16x', v, 0, p, 0, port, port)
                     for v, p, port, _ in RULES)
RULE_IDS = {r[:3]: i for i, r in enumerate(RULES, 1)}


def assist(device, batch, deadline, *, legacy=False, check=None):
    # One compact slot per CT direction, never a station ID. A reply is
    # classified against the same service tuple as the original direction.
    # Older callers supply seven fields and expect source-address
    # subtotals. The collector always supplies an explicit direction.
    if not batch or len(batch) > (8 if legacy else 32):
        raise ValueError('invalid batch size')
    width = len(batch[0])
    if width not in (7, 8) or any(len(row) != width for row in batch):
        raise ValueError('inconsistent batch')
    grouped = width == 7
    clients = {}
    wide = not legacy and (not grouped or len(batch) > 8)
    payload = bytearray(2116 if wide else 520)
    struct.pack_into('<I', payload, 0, len(batch))
    start = 4 if wide else 8
    payload[start:start + 192] = RULE_BANK
    sums, hits = [0] * 43, bytearray(32)
    for i, row in enumerate(batch):
        _, src, dst, sp, dp, proto, size = row[:7]
        direction = 0 if grouped else row[7]
        hits[i] = RULE_IDS[src.version, proto, dp]
        offset = start + 192 + i * (48 if wide else 40)
        struct.pack_into('!BBHH16s16s', payload, offset, src.version, proto, sp, dp,
                         src.packed, dst.packed)
        if wide:
            slot = clients.setdefault(src, len(clients)) if grouped else i
            payload[offset + 38] = slot
            payload[offset + 39] = direction
            struct.pack_into('<Q', payload, offset + 40, size)
            sums[slot] += size
            sums[32 + (proto == 17)] += size
            sums[34 + hits[i]] += size
    if check is not None and not check():
        raise ValueError('admission changed')
    if time.monotonic() >= deadline:
        return []
    if wide:
        try:
            rc = fcntl.ioctl(device, 0xc8445274, payload, True)
        except OSError as exc:
            # Older drivers reject the command before touching the mailbox.
            if exc.errno == errno.ENOTTY:
                return assist(device, batch[:8], deadline, legacy=True, check=check)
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
    labels = [(row[0], RULES[hit - 1][3]) for row, hit in zip(batch, matches)]
    if grouped:
        return labels
    return ('ACC6' if wide else 'FLOW'), labels


# The APK prerm can remove the entire ledger directory. Keep the lock,
# high-water mark and thermal latch on the same boot, outside that tree.
LEDGER_DIR = '/tmp/traffic'
BOOT_GUARD = '/tmp/traffic-cx0'
STORAGE_LOCK = '/tmp/.mtk-nvme-lock'
HARD_FAULT = '/etc/traffic/cx0.fault'
# The package's keep.d file disappears on actual deinstallation. Only
# the veto, never the live ledger or a boot permit, survives that case.
REMOVED_FAULT = '/etc/config/.traffic-cx0.fault'


def present(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def persist_fault(path, status):
    # A marker is a veto even if truncated. No flow data or routine flash
    # writes. Failure to persist must leave the RAM veto in force.
    if path is None:
        return
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(b'cx0 blocked v1\n')
            stream.flush()
            os.fsync(stream.fileno())
        parent = os.open(os.path.dirname(path), os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        status['fault_record'] = 'synced'
    except FileExistsError:
        status['fault_record'] = 'present'
    except OSError:
        status['fault_record'] = 'sync_failed'


def inherit_guard(directory, guard):
    # Caller holds both locks. Never replace a newer claim by an older
    # sample. Mixed versions are unsupported: stop the old launcher first.
    old, new = directory+'/cx0.attempt', guard+'/cx0.attempt'
    prev = previous_attempt(old)
    if prev:
        live = previous_attempt(new)
        if live and live[0] == prev[0] and live != prev:
            raise ValueError('conflicting attempts')
        if not live or prev[0] > live[0]:
            save(new, [1, *prev])
    cooling = directory+'/cx0.cooling'
    if present(cooling):
        os.replace(cooling, guard+'/cx0.cooling')


@contextmanager
def guard_locks(directory, guard):
    # Never unlink either lock on an upgrade. The order is boot then
    # legacy and neither contender waits, including an uninstall.
    if guard != directory or guard == BOOT_GUARD:
        os.makedirs(guard, mode=0o700, exist_ok=True)
    with ExitStack() as stack:
        held = []
        for folder in dict.fromkeys((guard, directory)):
            st = os.lstat(folder)
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or
                    st.st_mode & (0o077 if folder == guard and (guard != directory or guard == BOOT_GUARD) else 0o022)):
                raise ValueError('unsafe state directory')
            name = folder+'/cx0.lock'
            fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                    info.st_nlink != 1 or info.st_mode & 0o022):
                raise ValueError('unsafe lock')
            held.extend(((folder, st), (name, info)))

        def current():
            return all(os.path.samestat(prev, os.lstat(path)) for path, prev in held)

        if not current():
            raise ValueError('replaced lock')
        yield current


def persist_veto(durable, status):
    # A previous firmware may have no Traffic keep.d entry. Its default
    # /etc/config backup must still carry a veto after a package downgrade.
    if durable == HARD_FAULT:
        retained = {}
        persist_fault(REMOVED_FAULT, retained)
        status['config_veto'] = retained['fault_record']
    persist_fault(durable, status)


def quarantine(directory, guard, durable, status):
    fault = guard+'/cx0.fault'
    if durable and present(durable):
        status['state'] = 'quarantined'
        persist_veto(durable, status)
        return True
    if (present(fault) or present(directory+'/cx0.fault') or
            (durable == HARD_FAULT and present(REMOVED_FAULT))):
        status['state'] = 'quarantined'
        try:
            if not present(fault):
                with open(fault, 'x'):
                    pass
        finally:
            persist_veto(durable, status)
        return True
    return False


def retire():
    # Only the installed pre-deinstall script invokes this after procd
    # stop. An apk script error cannot roll back apk's file operations.
    # Do not touch the live tree on contention, stale state or I/O error.
    import shutil
    import tempfile
    state = {}
    try:
        directory = LEDGER_DIR if present(LEDGER_DIR) else BOOT_GUARD
        with guard_locks(directory, BOOT_GUARD) as current:
            if quarantine(directory, BOOT_GUARD, HARD_FAULT, state):
                veto = os.lstat(REMOVED_FAULT)
                if (state.get('config_veto') not in ('present', 'synced') or
                        not stat.S_ISREG(veto.st_mode) or not veto.st_size or
                        veto.st_uid != os.geteuid() or veto.st_mode & 0o022):
                    return False
            if directory != LEDGER_DIR:
                return not present(LEDGER_DIR)
            inherit_guard(directory, BOOT_GUARD)
            if not current():
                return False
            # Isolate the old inode before removal. A newly created
            # ledger must never be a target of recursive cleanup.
            staging = tempfile.mkdtemp(prefix='retiring-', dir=BOOT_GUARD)
            os.rename(directory, staging+'/ledger')
            shutil.rmtree(staging)
        return True
    except (OSError, TypeError, ValueError, RecursionError):
        return False


def storage_lock(stack):
    # Serialize only approved work with nvme_lock(). Do not block the
    # ledger on a restore, and keep the lock until any fault is durable.
    fd = os.open(STORAGE_LOCK, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stack.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
            info.st_nlink != 1 or info.st_mode & 0o022):
        raise ValueError('unsafe configuration lock')
    return lambda: os.path.samestat(info, os.lstat(STORAGE_LOCK))


def admission():
    try:
        from cx0_boot import admission as validate
    except ImportError:
        return None, 'root_unconfirmed'
    return validate()


def cx0(directory, status=None, *, guards=None):
    if status is None:
        status = {}
    status.clear()
    status.update(state='unavailable', accepted=None)
    if guards is None:
        guards = (BOOT_GUARD, HARD_FAULT) if os.path.normpath(directory) == LEDGER_DIR else (directory, None)
    guard, durable = guards
    try:
        with guard_locks(directory, guard) as current, ExitStack() as storage:
            if quarantine(directory, guard, durable, status):
                return []
            if guard != directory:
                try:
                    inherit_guard(directory, guard)
                except (TypeError, ValueError, OSError, RecursionError):
                    status['state'] = 'invalid_attempt'
                    return []
            try:
                token, refusal = admission()
                if token is None:
                    status['state'] = refusal
                    return []

                pinned = storage_lock(storage)

                def admitted():
                    return (current() and pinned() and token == admission()[0]
                            and not (durable and present(durable))
                            and not present(REMOVED_FAULT)
                            and (directory == guard or not present(directory+'/cx0.fault')))

                if not admitted():
                    status['state'] = 'root_unconfirmed'
                    return []
                return dispatch(directory, status, guard, admitted)
            finally:
                if present(guard+'/cx0.fault'):
                    persist_veto(durable, status)
    except (OSError, ValueError, struct.error) as error:
        # Never leak a validated result after a guard or lock failure.
        status['accepted'] = None
        for key in ('original_bytes', 'reply_bytes', 'abi'):
            status.pop(key, None)
        status['state'] = {errno.EAGAIN: 'busy', errno.ETIMEDOUT: 'timeout',
                           errno.EBADMSG: 'mismatch', errno.EPROTO: 'protocol_error',
                           errno.EHOSTDOWN: 'device_down'}.get(getattr(error, 'errno', None), 'io_error')
        return []


def snapshot_id(path):
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError('snapshot')
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def recent(tick):
    return (type(tick) is int and tick > 0 and
            0 <= time.clock_gettime_ns(time.CLOCK_BOOTTIME)//1000000 - tick <= 3000)


def previous_attempt(path):
    # A malformed high-water mark must never enable a replay.
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= 512:
        raise ValueError('attempt record')
    with open(path) as stream:
        version, tick, delta, meta = json.loads(stream.read(513))
    if (type(version) is not int or version != 1 or type(tick) is not int or tick <= 0 or
            any(type(item) is not list or len(item) != 5 or
                any(type(x) is not int for x in item) or min(item[:3]) < 0
                for item in (delta, meta))):
        raise ValueError('attempt record')
    return tick, tuple(delta), tuple(meta)


def dispatch(directory, status, guard, locks_current):
    fault = guard+'/cx0.fault'
    if not os.path.exists('/proc/npu/mirror'):
        return []
    deadline = time.monotonic() + .5
    delta, meta = directory+'/flow.delta', directory+'/conntrack.json'
    if not os.path.isfile(delta):
        status['state'] = 'no_sample'
        return []
    generation = snapshot_id(delta), snapshot_id(meta)
    ct = read(meta)
    if not isinstance(ct, dict) or not recent(ct.get('sample_mono_ms')):
        status['state'] = 'stale'
        return []
    tick = ct['sample_mono_ms']
    observed = ct.get('attribution')
    if (ct.get('available') is not True or ct.get('source') != 'conntrack' or
            ct.get('counter_coverage') != 'lifetime' or ct.get('closed_coverage') != 'complete' or
            any(type(ct.get(k)) is not int or ct[k] != 0 for k in
                ('counter_resets', 'invalid_rows', 'unknown_baselines')) or
            type(ct.get('interval_ms')) is not int or ct['interval_ms'] <= 0 or
            not isinstance(observed, dict) or
            any(type(observed.get(k)) is not int or not 0 <= observed[k] < 1 << 53
                for k in ('observed_bytes', 'client_bytes', 'router_bytes', 'unknown_bytes'))):
        status['state'] = 'incomplete'
        return []
    status['sample_mono_ms'] = tick
    claim = guard+'/cx0.attempt'
    try:
        previous = previous_attempt(claim)
    except (TypeError, ValueError, OSError, RecursionError):
        status['state'] = 'invalid_attempt'
        return []
    if previous:
        last, old_delta, old_meta = previous
        if tick <= last:
            status['state'] = ('duplicate' if tick == last and generation == (old_delta, old_meta)
                               else 'stale')
            return []
        if generation[0] == old_delta or generation[1] == old_meta:
            status['state'] = 'stale'
            return []
    batch = []
    seen = set()
    full = False
    with open(delta) as flows:
        for i in range(1024):
            row = flows.readline(513)
            if not row:
                break
            if not row.endswith('\n'):
                raise ValueError('delta row')
            key, original, reply = row.rstrip('\n').split('\t')
            parts = key.split('|')
            if (len(parts) != 8 or parts[6] != 'z:0' or
                    not re.fullmatch(r'id:[1-9][0-9]{0,19}', parts[7]) or
                    int(parts[7][3:]) >= 1 << 64):
                continue
            if parts[7] in seen:
                status['state'] = 'ambiguous'
                return []
            seen.add(parts[7])
            if full:
                continue
            family, proto, src, sp, dst, dp = parts[:6]
            if proto not in ('tcp', 'udp') or dp not in ('443', '80', '53'):
                continue
            src, dst = ipaddress.ip_address(src), ipaddress.ip_address(dst)
            proto = 6 if proto == 'tcp' else 17
            sp, dp = int(sp), int(dp)
            if (src.version != dst.version or family != 'ipv' + str(src.version) or
                    (src.version, proto, dp) not in RULE_IDS or not 0 <= sp <= 65535 or
                    not original.isdecimal() or not reply.isdecimal()):
                continue
            counts = int(original), int(reply)
            if not any(counts) or max(counts) >= 1 << 48:
                continue
            pending = [(key, src, dst, sp, dp, proto, size, direction)
                       for direction, size in enumerate(counts) if size]
            full = len(batch) + len(pending) > 32
            if not full:
                batch.extend(pending)
                full = len(batch) == 32
        status['scan_limited'] = bool(flows.read(1))
    if not batch:
        status['state'] = 'no_sample'
        return []
    attributed = observed['client_bytes'] + observed['router_bytes']
    if (attributed + observed['unknown_bytes'] != observed['observed_bytes'] or
            sum(row[6] for row in batch) > attributed):
        status['state'] = 'inconsistent'
        return []
    status['selected'] = len(batch)

    def current():
        return locks_current() and recent(tick) and generation == (snapshot_id(delta), snapshot_id(meta))

    if not current():
        status['state'] = 'stale'
        return []
    # Claim before even the five TRM queries. No re-submission of this
    # window after a busy device, a late result or a collector restart.
    save(claim, [1, tick, *generation])
    if not current():
        status['state'] = 'stale'
        return []
    if not ready(guard):
        status['state'] = 'load_or_mcu_unavailable'
        return []
    if time.monotonic() >= deadline:
        status['state'] = 'late'
        return []
    if not current():
        status['state'] = 'stale'
        return []
    with open('/proc/npu/mirror', 'rb', buffering=0) as device:
        if not current():
            status['state'] = 'stale'
            return []
        # Pre-arm before the ioctl. A killed caller or a failed state
        # write cannot silently re-enable an indeterminate exchange.
        with open(fault, 'x') as marker:
            marker.write(str(tick)+'\n')
        try:
            result = assist(device, batch, deadline, check=current)
        except OSError as exc:
            # These are quarantine paths in mirror.c. A device-down
            # response never establishes recovery and cannot clear a fault.
            if exc.errno not in (errno.EBADMSG, errno.EPROTO, errno.ETIMEDOUT):
                os.unlink(fault)
            raise
        except ValueError:
            status['state'] = 'mismatch'
            return []
        if not locks_current():
            status['state'] = 'stale'
            return []
        if result:
            abi, labels = result
            expected = batch if abi == 'ACC6' else batch[:8]
            if abi not in ('ACC6', 'FLOW') or [key for key, label in labels] != [r[0] for r in expected]:
                status['state'] = 'mismatch'
                return []
        os.unlink(fault)
    if not result or time.monotonic() >= deadline:
        status['state'] = 'late'
        return []
    if not current():
        status['state'] = 'stale'
        return []
    status.update(state='verified', accepted=len(labels), abi=abi)
    if abi == 'ACC6':
        # Host direction mapping of verified slots. These are already in
        # the CT ledger. FLOW has no byte receipt.
        status.update(original_bytes=sum(row[6] for row in batch if row[7] == 0),
                      reply_bytes=sum(row[6] for row in batch if row[7] == 1))
    return list(dict.fromkeys(labels))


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
    ids = None
    for key, (host, until) in pending.items():
        name = '|'.join(key)
        old = previous.get(name)
        if old and old[0] == until:
            ident = old[1]
        else:
            # Read the delta once, only if an observation needs a new binding.
            if ids is None:
                ids = flow_ids(directory, pending)
            if key not in ids:
                continue
            ident = ids[key]
        if name not in saved and len(saved) >= 8192:
            continue
        saved[name] = [until, ident]
        if ident:
            src, dst, sp, dp = key
            yield src, host, dst, sp, dp, ident


def flow_ids(directory, pending):
    import traffic_native
    result = traffic_native.flow_ids(directory, pending)
    if result is not None:
        return result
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
                    # Two lifetimes with the same tuple in this scan are ambiguous.
                    ident = fields[7] if len(fields) == 8 else 'legacy'
                    add(ids, key, ident)
    except OSError:
        ids.clear()
    return ids


def dual_stack_dns(rows, neighbours, state, conflicts, now, options=os.environ):
    """Match A over IPv6 and AAAA over IPv4 without sharing hints across devices."""
    tick = time.monotonic()
    old = state.pop('neighbours', None)
    if len(neighbours) > 8192:
        return []
    veto = set(options.get('TRAFFIC_VETO4', '').split())
    veto.update(options.get('TRAFFIC_VETO6', '').split())
    if 'all' in veto:
        return []
    veto.update(options.get('TRAFFIC_LOCAL', '').split())
    veto.update(conflicts)
    by_mac = {}
    for ip, hw in neighbours.items():
        if ip not in veto:
            by_mac.setdefault(hw, []).append(ip)
    # Never bridge a shared L2 address with multiple IPv4 owners.
    current = {}
    for hw, ips in by_mac.items():
        if 2 <= len(ips) <= 32 and sum(':' not in ip for ip in ips) == 1:
            current.update((ip, hw) for ip in ips)
    state['neighbours'] = [tick, now, current]
    if (not old or not 0 < tick - old[0] <= 60 or
            abs(now - old[1] - (tick - old[0])) > 2):
        return []
    stable = {ip: hw for ip, hw in current.items() if old[2].get(ip) == hw}
    if not stable:
        return []
    aliases = []
    for src, host, dest, until, sp, dp in rows:
        if sp or dp or until <= now or src not in stable or (':' in src) == (':' in dest):
            continue
        for ip in by_mac[stable[src]]:
            if ip in stable and (':' in ip) == (':' in dest):
                # Truncating would hide conflicts on a shared destination.
                if len(aliases) >= 8192:
                    return []
                aliases.append((ip, host, dest, 0, 0, 'dual'))
    return aliases


def active_hints(directory, scoped, deadline):
    """Project a large hint set onto the exact endpoint pairs used by classify."""
    if len(scoped) < 128 or time.monotonic() >= deadline:
        return None
    try:
        pairs = set()
        with open(directory + '/flow.delta') as stream:
            for i, line in enumerate(stream):
                if i >= 2048:
                    return None
                fields = line.partition('\t')[0].split('|')
                if len(fields) not in (7, 8):
                    return None
                if fields[6] == 'z:0':
                    pairs.add((fields[2], fields[4]))
        if not pairs or time.monotonic() >= deadline:
            return None
        # Both producers use expanded IPv6. Fall back on compact addresses
        # so that AWK's dnskey() remains the authority for legacy snapshots.
        def compact(ip):
            return ':' in ip and len(ip) != 39

        if any(compact(src) or compact(dst) for src, dst in pairs):
            return None
        selected = []
        for row in scoped:
            if compact(row[0]) or compact(row[2]):
                return None
            if (row[0], row[2]) in pairs:
                selected.append(row)
                if len(selected) > 2048 or len(selected) * 2 > len(scoped):
                    return None
        if time.monotonic() >= deadline:
            return None
        # Keep every alias, port, lifetime and cross-family proof in order.
        write(directory + '/active-dns.tsv', selected)
        return selected
    except (OSError, UnicodeError):
        return None


def name_limit(options):
    limit = options.get('TRAFFIC_NAME_LIMIT', '')
    limit = int(limit) if re.fullmatch(r'[0-9]{5,6}', limit) else 50000
    return min(150000, max(50000, limit))


def pending_names(directory, scoped, deadline, active=None, options=os.environ):
    """Use this round's in-memory DNS keys, never a previous file's row count."""
    if not scoped or time.monotonic() >= deadline:
        return ''
    try:
        # Preserve first-seen order for both incremental and full resolution.
        hosts = dict.fromkeys(row[1] for row in scoped if row[1] and row[1] != '-')
        # Pins can outlive DNS. Include even expired hosts in the label
        # projection, without adding them to the catalogue resolution queue.
        wanted = None
        matched = []
        if active is not None and os.path.getsize(directory+'/namemap.tsv') >= 32768:
            wanted = {row[1] for row in active}
            try:
                with open(directory+'/pins.tsv') as pins:
                    for i, line in enumerate(pins):
                        if i > 2048:
                            wanted = None
                            break
                        if i:
                            wanted.add(line.partition('\t')[2].partition('\t')[0].rstrip('\n'))
            except FileNotFoundError:
                pass
        limit = name_limit(options)
        rows = 0
        reset = ''
        with open(directory+'/namemap.tsv', encoding='utf-8', newline='\n') as stream:
            while time.monotonic() < deadline:
                # Count the tail in bounded batches after the last match.
                # Check the cache bound even when all names are known.
                batch = stream.readlines(16384)
                if not batch:
                    break
                rows += len(batch)
                if rows > limit:
                    reset = 'reset:'
                    hosts.clear()
                    hosts.update((row[1], None) for row in scoped if row[1] and row[1] != '-')
                    break
                if hosts or wanted is not None:
                    for line in batch:
                        host = line.partition('\t')[0].rstrip('\n')
                        hosts.pop(host, None)
                        if wanted is not None and host in wanted:
                            matched.append(line)
                            if len(matched) > 4096:
                                wanted = None
                        if not hosts and wanted is None:
                            break
        if time.monotonic() >= deadline:
            return ''
        if hosts:
            write(directory+'/newhosts.txt', ((host,) for host in hosts))
        elif wanted is not None and not reset:
            write(directory+'/active-names.tsv', ((line.rstrip('\n'),) for line in matched))
            return f'labels:names:{len(scoped)}:0|'
        return f'names:{len(scoped)}:{reset}{len(hosts)}|'
    except (OSError, UnicodeError):
        # A failed hint must not invalidate the device or DNS snapshot.
        return ''


def _read_identity(path):
    # Keep only one encoded block alongside the decoded rows. Small snapshots
    # use a single line. Older layouts fall through to the generic reader.
    try:
        with open(path, 'rb') as stream:
            head = stream.readline(2 * 1024 * 1024)
            if head.endswith(b'"logs":[\n'):
                state = json.loads(head + b']}')
                del head
                if not isinstance(state, dict) or state.get('logs') != []:
                    return {}
                logs = state['logs']
                while True:
                    block = stream.readline(256 * 1024)
                    last = block.endswith(b']}')
                    if not last and not block.endswith(b',\n'):
                        return {}
                    rows = json.loads(b'[' + block[:-2] + b']')
                    if not (1 <= len(rows) <= 256) or (not last and len(rows) != 256):
                        return {}
                    logs.extend(rows)
                    if len(logs) > 50000:
                        return {}
                    if last:
                        return state if not stream.read(1) else {}
            if not head.endswith(b'\n') and len(head) < 2 * 1024 * 1024:
                return json.loads(head)
    except (OSError, ValueError, RecursionError):
        return {}
    return read(path, {})


def _save_identity(path, state):
    # Keep atomic replacement. Let the JSON encoder batch the large list
    # without holding a second, multi-megabyte copy of the whole snapshot.
    logs = state['logs']
    if len(logs) <= 256:
        save(path, state)
        return
    with open(path + '.new', 'w', encoding='ascii', newline='\n') as stream:
        stream.write('{')
        for key, value in state.items():
            if key != 'logs':
                stream.write(json.dumps(key) + ':')
                json.dump(value, stream, separators=(',', ':'))
                stream.write(',')
        stream.write('"logs":[\n')
        # One bounded JSON block per line. The native reader starts exactly
        # at this round's first row and never parses other state fields.
        offset = stream.tell()
        for start in range(0, len(logs), 256):
            if start:
                stream.write(',\n')
            block = json.dumps(logs[start:start + 256], separators=(',', ':'))
            stream.write(block[1:-1])
        stream.write(']}')
    os.replace(path + '.new', path)
    return offset


def _resolver_logs(state, mode, agh, log, now, changed, limit, sources):
    # Our last snapshot is unique and in stable expiration order. Index only
    # the incoming burst, preserving the position of renewed keys on TTL ties.
    # Normalize older snapshots once during upgrade.
    logs = [row for row in state.pop('logs', ())
            if now < row[3] <= now + 600 and row[0] not in changed]
    hints = {}
    if not state.get('logs_ordered'):
        hints = {(a, b, c): t for a, b, c, t in logs}
        logs.clear()
    for name, filename, parse in [('adguard', agh, adguard), ('dnsmasq', log, dnsmasq)]:
        if mode == 'independent' or (name == 'dnsmasq' and mode != 'auto'):
            continue
        records, cursor, present = tail(filename, state.get(name, {}), binary=name == 'dnsmasq')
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
        del records
    limit = min(50000, int(limit) or 50000)
    if hints:
        if logs:
            expired = False
            for i, (src, host, dest, _) in enumerate(logs):
                until = hints.pop((src, host, dest), None)
                if until is not None:
                    logs[i] = (src, host, dest, until)
                    if until <= now:
                        expired = True
                    if not hints:
                        break
            if expired:
                logs = [row for row in logs if row[3] > now]
        logs.extend((*k, t) for k, t in hints.items() if t > now)
        del hints
        logs.sort(key=lambda r: r[3])
    del logs[:-limit]
    state['logs_ordered'] = True
    state['logs'] = logs
    return logs


def enrich(directory, mode, dev, agh, log, limit, dump='', scan_until=0, options=os.environ):
    os.umask(0o077)
    now = time.time()
    path = directory + '/identity.json'
    state = _read_identity(path)
    if mode not in ('auto', 'adguard', 'independent'):
        mode = 'independent'
    dev, _, key = dev.partition(',')
    tagged = tagged_scope(key)
    capture = ','.join((dev, *tagged[4])) if tagged else dev
    scope = [mode, dev, agh, log, key, capture, list(tagged[7]) if tagged else None]
    if not isinstance(state, dict):
        state = {}
    if state.get('scope') != scope:
        state = dict(scope=scope, token=os.urandom(16).hex(), clients=state.get('clients', {}))
    token = state['token']
    control = directory + '/observer.json'
    if read(control) != [capture, mode, token]:
        save(control, [capture, mode, token])
    neighbours = {}
    hosts6 = []
    clients = devices(dev, now, neighbours, dump, tagged, hosts6, (directory, state))
    if tagged and tagged[5] is None:
        marker = ':'.join(key.split(':', 4)[:4])
        write(directory + '/vlan6.hosts', [(marker, int(time.clock_gettime(time.CLOCK_BOOTTIME)),
                                           *sorted(hosts6)[:128])])
    old = state.pop('clients', {})
    # Keep previous owners through short gaps in neighbour visibility.
    old = {ip: item for ip, item in old.items() if now < item[1] <= now + 600}
    changed = {ip for ip in clients if ip in old and clients[ip][0] != old[ip][0]}
    expires = now + 600
    old.update((ip, [item[0], expires]) for ip, item in clients.items())
    state['clients'] = old if len(old) <= 8192 else dict(islice(old.items(), len(old) - 8192, None))
    # A reused address cannot name all of the session's historical bytes.
    conflicts = set(read(directory+'/conflicts.json', []))
    if changed:
        conflicts.update(changed)
        save(directory+'/conflicts.json', sorted(conflicts)[-8192:])
    write(directory+'/devices.tsv', ((ip, *item[:3]) for ip, item in clients.items() if ip not in conflicts))
    # Session totals stay anonymous after IP reuse. The short window can
    # recover once two consecutive scans confirm the new owner.
    write(directory+'/window-devices.tsv', (
        (ip, owner, 'Wi-Fi ' + owner if hw != owner and name in (hw, 'Wi-Fi ' + hw) else name, path)
        for ip, (hw, name, path, owner) in clients.items()))
    del old, clients
    sources = []
    logs = _resolver_logs(state, mode, agh, log, now, changed, limit, sources)
    passive = ()
    snapshot = read(directory+'/observed.json')
    if snapshot and snapshot[0] == token and 0 <= now - snapshot[1] <= 4:
        sources.append('passive')
        passive = [row for row in snapshot[2] if now < row[3] <= now+600 and row[0] not in changed
                   and (row[4] or mode != 'adguard')]
    del snapshot
    if changed:
        # Discard the old observer epoch when an address changes owner.
        state['token'] = os.urandom(16).hex()
        save(control, [capture, mode, state['token']])
    # Reiterate the bounded log cache without retaining another 50k tuples.
    def rows():
        for row in logs:
            yield (*row, 0, 0)
        yield from passive

    # Resolver rows never carry ports. Only passive TCP hints need CT binding.
    extras = list(scope_hosts(directory, passive, state, now))
    extras.extend(dual_stack_dns(rows(), neighbours, state, conflicts, now, options))
    del rows, neighbours, passive
    offset = _save_identity(path, state)
    # Never share a previous mode or previous IP owner with lifetime pins.
    write(directory+'/epoch', [(state['token'],)])
    del state

    receipt = {}
    rules = cx0(directory, receipt, guards=(BOOT_GUARD, HARD_FAULT))
    write(directory+'/cx0.tsv', rules)
    scoped = publish_dnsmap(directory, offset, logs, extras)
    del logs, extras
    hint = project_names(directory, scoped, scan_until, options)
    return hint + json.dumps(dict(sources=sources, cx0=len(rules), classifier=receipt), separators=(',', ':'))


class PublishedRows:
    """Native count for projection, with replay on Python fallback only."""
    def __init__(self, path, count):
        self.path = path
        self.count = count

    def __len__(self):
        return self.count

    def __iter__(self):
        with open(self.path) as stream:
            for line in stream:
                yield tuple(line.rstrip('\n').split('\t'))


def publish_dnsmap(directory, offset, logs, extras):
    path = directory + '/dnsmap.tsv'
    if offset:
        import traffic_native
        count = traffic_native.dnsmap(directory, offset, len(logs), extras)
        if count is not None:
            return PublishedRows(path, count)
    scoped = {(src, host, dest, 0, 0): None for src, host, dest, _ in logs}
    scoped.update((row, None) for row in extras)
    write(path, scoped)
    return scoped


def project_names(directory, scoped, scan_until, options):
    if not scan_until or not scoped:
        return ''
    import traffic_native
    project = options.get('TRAFFIC_ACTIVE_HINTS') == '1'
    hint = traffic_native.project(directory, len(scoped), project, name_limit(options), scan_until)
    if hint is not None:
        return hint
    active = active_hints(directory, scoped, scan_until) if project else None
    labels = active
    # A small DNS set can still refer to a large session name cache.
    if project and active is None and len(scoped) < 128:
        labels = scoped
    hint = pending_names(directory, scoped, scan_until, labels, options)
    if active is not None:
        hint = 'active:' + hint
    return hint


if __name__ == '__main__':
    if sys.argv[1:] == ['--retire']:
        if not retire():
            sys.exit('traffic: guard busy or incomplete, check preserved state before reinstall')
        sys.exit(0)
    started = time.monotonic()
    # Fall back to the collector scan before the three-second identity timeout.
    receipt = enrich(*sys.argv[1:7], dump=os.environ.pop('TRAFFIC_NEIGH6', ''),
                     scan_until=started + 2 if os.environ.get('TRAFFIC_SCAN_NAMES') == '1' else 0)
    prefix = ''
    if len(sys.argv) == 9 and sys.argv[7] == '--idle-window':
        # Leave a full two seconds for the standalone helper if enrichment
        # was slow. Never retry a partially published window for this tick.
        if time.monotonic() - started < .75:
            try:
                from window import publish_current
                os.chdir(sys.argv[1])
                publish_current(sys.argv[2], int(sys.argv[8]))
            except Exception:
                prefix = 'failed:'
            else:
                prefix = 'window:'
    print(prefix + receipt)
