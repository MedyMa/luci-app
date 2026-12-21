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
    with patch.object(identity.glob, 'glob', return_value=['mock']), \
            patch.object(identity, 'read', return_value=dict(schema=1,firmware_ready=True,mcu_alive=True)), \
            patch.object(identity, 'command') as read:
        # Exercise the actual dispatcher without opening the device.
        tmp = tempfile.TemporaryDirectory()
        try:
            with patch.object(identity.os.path, 'exists', side_effect=lambda p: p == '/proc/npu/mirror'), \
                    patch.object(identity, 'assist', return_value=[('key','QUIC')]) as work, \
                    patch.object(identity, 'open', create=True) as files:
                def sample_file(path, *args, **kwargs):
                    if path == '/proc/npu/mirror':
                        return open('/dev/null', 'rb')
                    return open(path, *args, **kwargs)
                files.side_effect=sample_file
                ledger=Path(tmp.name)/'flow.delta'
                data='ipv4|udp|192.0.2.1|1234|198.51.100.2|443\t101\t203\n'
                ledger.write_text(data)
                for core in ('Core0','Core1','Core2','Core3','CoreM'):
                    for peak in (94999,95000,100000):
                        work.reset_mock()
                        files.reset_mock()
                        read.return_value=json.dumps(sample(core,peak))
                        result=identity.cx0(tmp.name)
                        assert bool(result)==(peak<95000) and work.call_count==int(peak<95000)
                        assert len(files.call_args_list)==1+int(peak<95000)
                        assert ledger.read_text()==data
            print('PASS dispatcher, no mirror open at threshold, unchanged directional ledger')
        finally:
            tmp.cleanup()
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
