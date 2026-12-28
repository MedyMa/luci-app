# SPDX-License-Identifier: Apache-2.0
"""Isolated R4 admission experiment. No approval writer or recovery action."""
import os
import re
import stat

READY = '/tmp/mtk-boot-ready'
PREINIT = '/tmp/mtk-preinit-ok'
FITRW_BOOT = '/tmp/traffic-fitrw-boot'
APPROVAL = '/tmp/traffic-cx0/approved-boot'
UNSETTLED = ('/tmp/.mtk-restore', '/tmp/mtk-nvme-reboot', '/tmp/mtk-upgrade-intent',
             '/tmp/mtk-restore-failed', '/tmp/mtk-pending', '/tmp/mtk-cleanup',
             '/tmp/mtk-restored', '/tmp/sysupgrade.tar', '/sysupgrade.tgz',
             '/tmp/nvme-candidate', '/tmp/nvme-trial', '/.nvme-trial')


def require(value):
    if not value:
        raise ValueError('unconfirmed root')


def absent(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def record(path, data, modes, device):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, 'rb', opener=opener) as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == 0
                and stat.S_IMODE(st.st_mode) in modes and st.st_dev == device
                and st.st_size == len(data) and f.read(len(data)+1) == data)
        after = os.lstat(path)
        require(os.path.samestat(after, st) and after.st_ctime_ns == st.st_ctime_ns)
        return st.st_dev, st.st_ino, st.st_ctime_ns


def text(path):
    with open(path, 'rb') as f:
        raw = f.read(129)
    require(0 < len(raw) <= 128 and raw.endswith(b'\n'))
    return raw[:-1].decode('ascii')


def block_id(path):
    st = os.stat(path)
    require(stat.S_ISBLK(st.st_mode))
    return '%d:%d' % (os.major(st.st_rdev), os.minor(st.st_rdev))


def mounts():
    result = {}
    with open('/proc/self/mountinfo', 'rb') as f:
        raw = f.read(262145)
    require(0 < len(raw) <= 262144 and raw.endswith(b'\n'))
    for line in raw.splitlines():
        front, back = line.split(b' - ', 1)
        fields = front.split()
        target = fields[4]
        require(target not in (b'/overlay/upper', b'/overlay/work', b'/overlay/.fs_state',
                               b'/etc', b'/etc/config', b'/etc/traffic', b'/tmp/traffic-cx0',
                               b'/tmp/mtk-boot-ready', b'/tmp/mtk-preinit-ok', b'/tmp/traffic-fitrw-boot'))
        if target not in (b'/', b'/overlay', b'/tmp'):
            continue
        require(target not in result and fields[5].split(b',')[0] == b'rw')
        fs, source, options = back.decode('ascii').split()
        require(options.split(',')[0] == 'rw')
        result[target] = (int(fields[0]), fields[2].decode('ascii'),
                          fields[3].decode('ascii'), fs, source, options.split(','))
    return result


def proof():
    require(text('/tmp/sysinfo/board_name') == 'bananapi,bpi-r4')
    require(all(absent(p) for p in UNSETTLED))
    boot = text('/proc/sys/kernel/random/boot_id')
    require(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', boot)
            and int(boot.replace('-', ''), 16))
    entries = mounts()
    temp = entries[b'/tmp']
    require(temp[2:4] == ('/', 'tmpfs'))
    device = os.stat('/tmp').st_dev
    root = entries[b'/']
    # Current stock fitrw boots have no vendor restore scripts. Require
    # a distinct late-boot witness and the full mount checks below. Never
    # use it for NVMe or to complete a partial legacy pair.
    if root[3] == 'overlay' and absent(PREINIT) and absent(READY):
        pre = 'stock-fitrw'
        done = record(FITRW_BOOT, (boot + '\n').encode('ascii'), (0o600,), device)
    else:
        pre = record(PREINIT, b'', (0o600, 0o644, 0o640), device)
        done = record(READY, b'', (0o600, 0o644, 0o640), device)
    if root[3] == 'overlay':
        overlay = entries[b'/overlay']
        require(root[2] == '/' and root[4] == 'overlayfs:/overlay'
                and 'upperdir=/overlay/upper' in root[5] and 'workdir=/overlay/work' in root[5]
                and overlay[1] == text('/sys/class/block/fitrw/dev') == block_id('/dev/fitrw')
                and overlay[2] == '/' and overlay[3] in ('ext4', 'f2fs')
                and overlay[4] == '/dev/fitrw' and os.readlink('/overlay/.fs_state') == '2'
                and absent('/tmp/nvme-device'))
        backing = overlay[:5]
    else:
        # S96 clears the two trial files only after a successful external pivot.
        require(root[3] == 'ext4' and re.fullmatch(r'/\.(nvme|r4)-root\.[A-Za-z0-9]{6}', root[2])
                and re.fullmatch(r'/dev/nvme[0-9]+n[0-9]+p[0-9]+', root[4])
                and root[1] == text('/tmp/nvme-device') == block_id(root[4]))
        backing = root[:5]
    return ('r4-boot-v2 %s %s\n' % (boot, repr((pre, done, temp[:2], root[:5], backing)))).encode('ascii')


def admission():
    try:
        tag = proof()
    except (OSError, ValueError, KeyError, IndexError):
        return None, 'root_unconfirmed'
    try:
        folder = os.lstat(os.path.dirname(APPROVAL))
        require(stat.S_ISDIR(folder.st_mode) and folder.st_uid == 0 and
                stat.S_IMODE(folder.st_mode) == 0o700 and folder.st_dev == os.stat('/tmp').st_dev)
        return (tag, record(APPROVAL, tag, (0o600,), folder.st_dev)), None
    except (OSError, ValueError):
        return None, 'boot_approval_required'
