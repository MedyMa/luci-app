#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the optional Traffic classifier offline. Pass a matching mtk_npu source directory."""
import ctypes
import ipaddress
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'root/usr/share/traffic'))
import identity


def sample(core, peak):
    values = dict.fromkeys(('Core0','Core1','Core2','Core3','CoreM'), 0)
    values[core] = peak
    return dict(available=True, coverage='complete', schema=1, unit='mean_core_busy_percent',
                core_count=5, cores=values, percent_milli=peak//5)


def guards():
    import cx0_boot as boot
    boot_id = '12345678-1234-1234-1234-123456789abc'
    info = {'/tmp/sysinfo/board_name': 'bananapi,bpi-r4', '/proc/sys/kernel/random/boot_id': boot_id,
            '/sys/class/block/fitrw/dev': '259:1'}
    mounts = {b'/tmp': (1, '0:1', '/', 'tmpfs', 'tmpfs', []),
              b'/': (2, '0:2', '/', 'overlay', 'overlayfs:/overlay',
                     ['upperdir=/overlay/upper', 'workdir=/overlay/work']),
              b'/overlay': (3, '259:1', '/', 'f2fs', '/dev/fitrw', [])}
    def witness(path, data, modes, device):
        assert path == boot.FITRW_BOOT and modes == (0o600,) and data == (boot_id+'\n').encode()
        return (device, 10, 20)
    with patch.object(boot, 'text', side_effect=info.__getitem__), patch.object(boot, 'mounts', return_value=mounts), \
            patch.object(boot, 'block_id', return_value='259:1'), patch.object(boot.os, 'readlink', return_value='2'), \
            patch.object(boot, 'absent', return_value=True) as absent, patch.object(boot, 'record', side_effect=witness) as rec:
        assert b'stock-fitrw' in boot.proof()
        with patch.object(boot, 'APPROVAL', '/no-such-test-approval/permit'):
            assert boot.admission() == (None, 'boot_approval_required')
        rec.side_effect = ValueError
        assert boot.admission() == (None, 'root_unconfirmed')
        absent.side_effect = lambda p: p != boot.PREINIT
        assert boot.admission() == (None, 'root_unconfirmed') and rec.call_args.args[0] == boot.PREINIT
        absent.side_effect = lambda p: p != '/tmp/mtk-pending'
        assert boot.admission() == (None, 'root_unconfirmed')
    print('PASS stock fitrw witness, missing approval, absent witness, incomplete legacy pair and restore veto')
    real_read = identity.read
    def fixture(path, *args):
        if path == 'mock':
            return dict(schema=1,firmware_ready=True,mcu_alive=True)
        return real_read(path, *args)
    with patch.object(identity.glob, 'glob', return_value=['mock']), \
            patch.object(identity, 'read', side_effect=fixture), patch.object(identity, 'command') as read:
        for core in ('Core0','Core1','Core2','Core3','CoreM'):
            for peak in (94999,95000,100000):
                with tempfile.TemporaryDirectory() as tmp, \
                        patch.object(identity, 'STORAGE_LOCK', tmp+'/storage.lock'), \
                        patch.object(identity, 'REMOVED_FAULT', tmp+'/removed'), \
                        patch.object(identity, 'admission', return_value=('fixture', None)), \
                        patch.object(identity.os.path, 'exists', side_effect=lambda p: p == '/proc/npu/mirror'), \
                        patch.object(identity, 'assist') as work, patch.object(identity, 'open', create=True) as files:
                    def sample_file(path, *args, **kwargs):
                        return open('/dev/null', 'rb') if path == '/proc/npu/mirror' else open(path, *args, **kwargs)
                    files.side_effect = sample_file
                    key = 'ipv4|udp|192.0.2.1|1234|198.51.100.2|443|z:0|id:1'
                    work.return_value = ('ACC6', [(key, 'QUIC')]*2)
                    ledger = Path(tmp)/'flow.delta'
                    data = key+'\t101\t203\n'
                    ledger.write_text(data)
                    tick = time.clock_gettime_ns(time.CLOCK_BOOTTIME)//1000000
                    (Path(tmp)/'conntrack.json').write_text(json.dumps(dict(sample_mono_ms=tick, available=True,
                        source='conntrack', counter_coverage='lifetime', closed_coverage='complete', interval_ms=1000,
                        counter_resets=0, invalid_rows=0, unknown_baselines=0,
                        attribution=dict(observed_bytes=304, client_bytes=304, router_bytes=0, unknown_bytes=0))))
                    read.return_value=json.dumps(sample(core,peak))
                    status = {}
                    result = identity.cx0(tmp, status)
                    assert bool(result) == (peak < 95000) and work.call_count == int(peak < 95000), status
                    assert sum(c.args[0] == '/proc/npu/mirror' for c in files.call_args_list) == int(peak < 95000)
                    if result:
                        assert status['original_bytes'] == 101 and status['reply_bytes'] == 203
                    assert ledger.read_text() == data
                    assert identity.cx0(tmp, status) == [] and status['state'] == 'duplicate'
        print('PASS dispatcher, no mirror open at threshold, unchanged directional ledger and duplicate rejection')
        for core in ('Core0','Core1','Core2','Core3','CoreM'):
            for peak in (0,94999,95000,100000):
                read.return_value=json.dumps(sample(core,peak))
                assert identity.ready() == (peak < 95000), (core,peak)
            value=sample(core,0)
            del value['cores'][core]
            read.return_value=json.dumps(value)
            assert not identity.ready()
        print('PASS five cores, zero, 94.999, 95, 100 percent, missing core')


def joint(root):
    # Use the checked-in driver test adapter. The caller constructs the real
    # ioctl body, the adapter executes both C implementations without MMIO.
    model=runpy.run_path(str(root/'tests/account_receipt.py'))['model']
    with tempfile.TemporaryDirectory() as tmp:
        so=Path(tmp)/'account.so'
        subprocess.run(['cc','-std=gnu11','-O2','-fno-strict-aliasing','-Wall','-Werror',
                        '-shared','-fPIC','-I',root/'src/inc','-x','c','-','-o',so],
                       text=True,input=model(root),check=True)
        lib=ctypes.CDLL(str(so))
        lib.reset_model.restype=None
        lib.submit.restype=ctypes.c_long
        lib.submit.argtypes=[ctypes.c_void_p,ctypes.c_int]

        def submit(fd,cmd,buf,*args):
            assert (cmd,len(buf)) in ((0xc8445274,2116),(0xc2085273,520))
            view=(ctypes.c_ubyte*len(buf)).from_buffer(buf)
            rc=lib.submit(view, int(len(buf)==2116))
            if rc < 0:
                raise OSError(-rc,'model')
            return rc

        rows,expected=[],[]
        for i in range(32):
            family,proto,port,label=identity.RULES[i%8]
            src,dst=(('192.0.2.1','198.51.100.5') if family==4 else ('2001:db8::1','2001:db8::2'))
            rows.append((str(i),ipaddress.ip_address(src),ipaddress.ip_address(dst),
                         4000+i,port,proto,(1<<48)-1-i))
            expected.append((str(i),label))
        with patch.object(identity.fcntl,'ioctl',side_effect=submit):
            for n in range(1,33):
                lib.reset_model(-1)
                got=identity.assist(None,rows[:n],time.monotonic()+5)
                assert got==expected[:n] and lib.requests()==1,(n,got)
            print('PASS Traffic to driver and firmware, v5 and v6, IPv4/IPv6 TCP/UDP, 1..32 and 48-bit values')
            for error in (0,172,383):
                lib.reset_model(error)
                try:
                    identity.assist(None,rows,time.monotonic()+5)
                except (ValueError,OSError):
                    assert lib.requests()==1 and lib.replies()==0
                else:
                    raise AssertionError('accepted inconsistent counters')
            print('PASS corrupted totals rejected, one attempt, no credited batch')


if __name__=='__main__':
    if len(sys.argv)>1:
        joint(Path(sys.argv[1]).resolve())
    guards()
