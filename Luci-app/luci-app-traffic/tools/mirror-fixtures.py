"""Feed synthetic observer windows through the production DPDK RPC parser."""
from io import StringIO
import json
from pathlib import Path
import runpy

rpc = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                         'luci-app-dpdk/root/usr/libexec/rpcd/luci.dpdk'))
path_header = '# path-l2-v2 ' + rpc['PATH_FIELDS'] + ' ' + rpc['WIFI_PATH'] + '\n'
copy_header = '# ppe-copy-v1 ' + rpc['COPY_FIELDS'] + '\n'
rx_header = '# tdma-rx-v3 ' + ' '.join(rpc[key] for key in ('RX_FIELDS', 'WIFI_RX', 'RX_QUALITY')) + '\n'
path = '5 1 4 4 1 0 5 3 2 2 1 2 0 2 3'
no_wifi = '5 1 4 4 1 0 5 0 0 0 0 0 0 0 0'
copies = '5 3 2 1 4 0 4 1 0'
rx = '0 8 7 448 2 5 6 1 0 0 0 1000 4 3 2 320 4 1 0 0 7 0'
rejected = '0 7 0 0 0 0 0 0 0 0 7 8800 0 0 0 0 0 0 0 0 1 7'


def sample(p, c, ring, all_rings=False):
    rings = [ring] + [str(i) + (' 1' if all_rings else ' 0') + ' 0' * 20 for i in range(1, 4)]
    stats = rpc['hardware_counts'](
        StringIO(copy_header + c + '\n') if c else None,
        StringIO(rx_header + '\n'.join(rings) + '\n'),
        StringIO(path_header + p + '\n'))
    q = rpc['observation'](stats, c, p, 'invalid')
    stats['mirror_observation'] = q
    stats['rx_observer'] = 'sampled' if q['tdma'] in ('valid', 'limited') else q['tdma']
    return stats


print(json.dumps({
    'observed': sample(path, copies, rx),
    'consistent': sample(path, '5 3 2 1 3 0 4 1 0', rx, True),
    'idle': sample(no_wifi, None, '0' + ' 0' * 21),
    'contradiction': sample(path, '5 3 2 1 4 0 5 0 0', rx),
    'partial': sample(no_wifi, None, '0 1' + ' 0' * 19 + ' 1'),
    'missing': sample(no_wifi, None, rejected),
    'empty': sample(no_wifi, '0' + ' 0' * 8, '0 1' + ' 0' * 20),
    'mixed': sample(path.replace(' 0 5 3 ', ' 0 0 3 '), copies, rx),
}))
