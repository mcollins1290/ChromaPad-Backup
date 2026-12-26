"""Shared pad helpers: device identity, quiescing, copy rules and boot validation."""
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import time
import zlib

CID = '150100414a4e4234520735a5fac66300'
ROOT_UUID = '89ebf872-79e9-488b-84d7-5ffb49263c0e'
FAT_UUID = 'B1C3-F827'
SIZE = 15634268160
PARTS = [(139264, 1046528, 'c'), (3289088, 27246592, '83')]
RANGES = [(0, 71303168), (607125504, 1684013056)]
MBR_SHA = 'e7ac296d23ef572ae908c377af0289ef0a7a355bd4603e0fd66e85d1fee2b60b'
USB_ARGS = ['usbcore.autosuspend=-1', 'usbcore.usbfs_memory_mb=256',
            'usbcore.old_scheme_first=1', 'usbcore.quirks=0781:5581:k',
            'usb-storage.delay_use=5', 'usb-storage.quirks=0781:5581:um']
EXCLUDES = ['/dev/*', '/proc/*', '/sys/*', '/run/*', '/tmp/*', '/mnt/*',
            '/media/*', '/boot/emmc/*', '/var/tmp/*', '/var/log/*', '/lost+found',
            '/root/.codex/logs_*.sqlite*', '/root/.codex/models_cache.json',
            '/var/cache/chromapad-recovery-artifacts']
RSYNC = ['rsync', '-aHAXx', '--numeric-ids', '--delete'] + ['--exclude='+x for x in EXCLUDES]
VOLATILE_DIRS = {'dev/', 'proc/', 'sys/', 'run/', 'tmp/', 'mnt/', 'media/',
                 'boot/emmc/', 'var/tmp/', 'var/log/'}


def require(test, message):
    if not test:
        raise RuntimeError(message)


def run(*args, timeout=None):
    return subprocess.check_output([str(a) for a in args], text=True, timeout=timeout).strip()


def command(*args, **kwargs):
    subprocess.run([str(a) for a in args], check=True, **kwargs)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def record(path, value):
    path.write_text(json.dumps(value, indent=2)+'\n')


def comparison_result(difference):
    """Ignore only mtime drift on directories whose transient contents we exclude."""
    blocking, ignored = [], []
    for line in difference.splitlines():
        if not line:
            continue
        if line[:12] == '.d..t...... ' and line[12:] in VOLATILE_DIRS:
            ignored.append(line)
        else:
            blocking.append(line)
    return {'blocking': blocking, 'ignored_volatile_directory_mtimes': ignored}


def digest(path, offset=0, length=None):
    h = hashlib.sha256()
    with Path(path).open('rb', buffering=0) as f:
        f.seek(offset)
        while length is None or length > 0:
            b = f.read(4*1024*1024 if length is None else min(length, 4*1024*1024))
            if not b:
                require(length is None, 'Short read: '+str(path))
                break
            h.update(b)
            if length is not None:
                length -= len(b)
    return h.hexdigest()


def validate_mbr(data):
    require(len(data) == 512 and hashlib.sha256(data).hexdigest() == MBR_SHA, 'Unexpected MBR')
    require(data[510:] == b'\x55\xaa', 'Missing MBR signature')
    actual = [(struct.unpack_from('<II', data, 446+i*16+8) + (format(data[446+i*16+4], 'x'),)) for i in range(2)]
    require(actual == PARTS, 'Unexpected partition geometry')
    require(not any(data[478:510]), 'Unexpected extra partitions')


def source_identity(printers_stopped=True):
    require(os.geteuid() == 0, 'Run as root')
    require(Path('/etc/chromapad-emmc').is_file(), 'Not the installed Debian eMMC system')
    devices = [p for p in Path('/sys/block').glob('mmcblk*') if (p/'device/cid').is_file() and (p/'device/cid').read_text().strip() == CID]
    require(len(devices) == 1, 'Pinned eMMC missing or ambiguous')
    p = devices[0]
    require('ffe07000.mmc' in str((p/'device').resolve()), 'Wrong controller')
    disk = Path('/dev')/p.name
    require(run('findmnt', '-n', '-o', 'SOURCE', '--mountpoint', '/') == str(disk)+'p2', 'Root is not the pinned eMMC')
    require(run('findmnt', '-n', '-o', 'UUID', '--mountpoint', '/') == ROOT_UUID, 'Wrong root UUID')
    require(run('findmnt', '-n', '-o', 'SOURCE', '--mountpoint', '/boot/emmc') == str(disk)+'p1', 'Wrong FAT source')
    require(run('findmnt', '-n', '-o', 'UUID', '--mountpoint', '/boot/emmc') == FAT_UUID, 'Wrong FAT UUID')
    require(run('blockdev', '--getsize64', disk) == str(SIZE), 'Wrong eMMC capacity')
    with disk.open('rb') as f:
        validate_mbr(f.read(512))
    for suffix in ('boot0', 'boot1'):
        require((Path('/sys/class/block')/(p.name+suffix)/'ro').read_text().strip() == '1', 'Hardware boot area not read-only')
    for i in (range(1, 9) if printers_stopped else ()):
        r = subprocess.run(['systemctl', 'is-active', 'klipper-'+str(i)+'.service'], capture_output=True, text=True)
        require(r.stdout.strip() == 'inactive', 'Stop printer services before backup')
    args = Path('/proc/cmdline').read_text().strip()
    require(all(a in args.split() for a in USB_ARGS), 'USB policy missing')
    return {'disk': str(disk), 'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'cid': CID, 'root_uuid': ROOT_UUID, 'fat_uuid': FAT_UUID, 'cmdline': args,
            'kernel': run('uname', '-r'), 'boot_entry_sha256': digest('/boot/emmc/emmc_autoscript')}


def unmount_image_point(point, attempts=16):
    """Allow terminating copy children time to release a mount; never force it."""
    for attempt in range(attempts):
        try:
            command('umount', point, timeout=5)
            return
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 32 or attempt == attempts-1:
                raise
            time.sleep(1)


def cleanup_image(image, loops, mounts):
    """Clean independent partitions even if one stays busy; retain its loop."""
    errors, busy = [], set()
    for loop, point in reversed(mounts):
        try:
            unmount_image_point(point)
        except Exception as exc:
            busy.add(loop)
            errors.append(str(point)+': '+str(exc))
    for loop in reversed(loops):
        if loop in busy:
            continue
        try:
            require(re.fullmatch(r'/dev/loop[0-9]+', loop), 'Unexpected cleanup loop')
            require(run('losetup', '-n', '-O', 'BACK-FILE', loop) == str(image), 'Cleanup loop backing file changed')
            command('losetup', '-d', loop)
        except Exception as exc:
            errors.append(loop+': '+str(exc))
    require(not errors, 'Image cleanup incomplete: '+'; '.join(errors))


@contextlib.contextmanager
def quiesced(work):
    timers = run('systemctl', 'list-units', '--type=timer', '--state=active', '--no-legend', '--plain').splitlines()
    units = [s.split()[0] for s in timers]
    units += ['ChromaScreen.service'] + ['moonraker-'+str(i)+'.service' for i in range(1, 9)]
    units += ['nginx.service', 'packagekit.service', 'cron.service']
    active = [u for u in units if subprocess.run(['systemctl', 'is-active', '--quiet', u]).returncode == 0]
    record(work/'quiesce.json', {'utc': stamp(), 'originally_active': active, 'restored': False})
    try:
        if active:
            command('systemctl', 'stop', *active, timeout=120)
        for unit in ['apt-daily.service', 'apt-daily-upgrade.service', 'dpkg-db-backup.service']:
            require(subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode != 0, 'Package job active: '+unit)
        with contextlib.ExitStack() as locks:
            for p in ['/var/lib/dpkg/lock-frontend', '/var/lib/dpkg/lock']:
                f = locks.enter_context(open(p, 'a'))
                fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    finally:
        # Restore only units active on entry. Never enable or start printer services.
        if active:
            command('systemctl', 'start', *active, timeout=120)
        record(work/'quiesce.json', {'utc': stamp(), 'originally_active': active, 'restored': True})


def validate_boot(fat, root):
    entry = (fat/'emmc_autoscript').read_bytes()
    require(len(entry) > 72, 'Short boot entry')
    header = bytearray(entry[:64]); header[4:8] = bytes(4)
    require(struct.unpack_from('>I', entry)[0] == 0x27051956 and entry[30] == 6, 'Invalid script header')
    require(zlib.crc32(header) == struct.unpack_from('>I', entry, 4)[0], 'Bad script header CRC')
    require(len(entry)-64 == struct.unpack_from('>I', entry, 12)[0], 'Bad script length')
    require(zlib.crc32(entry[64:]) == struct.unpack_from('>I', entry, 24)[0], 'Bad script data CRC')
    script = entry[72:].rstrip(b'\0').decode()
    lines = [s for s in script.splitlines() if s.startswith("setenv bootargs '")]
    require(len(lines) == 1, 'Ambiguous boot arguments')
    args = lines[0][17:-1].split()
    require('root=UUID='+ROOT_UUID in args, 'Wrong boot root')
    require([a for a in args if a.startswith('console=')] == ['console=ttyAML0,115200n8'], 'Unexpected console policy')
    require('fsck.repair=preen' in args and 'quiet' not in args and not any(a.startswith('systemd.show_status=') for a in args), 'Unexpected fsck/status policy')
    require(all(args.count(a) == 1 for a in USB_ARGS), 'Missing USB settings')
    gens = set(re.findall(r'debian/([A-Za-z0-9_-]+)/', script))
    require(len(gens) == 1, 'Ambiguous active generation')
    generation = gens.pop()
    manifest = json.loads((fat/'debian'/generation/'boot-manifest.json').read_text())
    for name, rec in manifest['files'].items():
        require(Path(name).name == name, 'Unsafe boot manifest filename')
        p = fat/'debian'/generation/name
        require(p.stat().st_size == rec['bytes'] and digest(p) == rec['sha256'], 'Boot asset changed: '+name)
    require(digest(fat/'emmc_autoscript') == digest(fat/'debian'/generation/'emmc_autoscript'), 'Active entry mismatch')
    require('UUID='+ROOT_UUID+' / ext4' in (root/'etc/fstab').read_text(), 'Wrong fstab root')
    require('UUID='+FAT_UUID+' /boot/emmc vfat' in (root/'etc/fstab').read_text(), 'Wrong fstab FAT')
    require('PS1=' in (root/'root/.bashrc').read_text(), 'Missing custom root shell')
    require((root/'etc/udev/rules.d/99-chromapad-usb-storage-no-media-poll.rules').is_file(), 'Missing storage polling rule')
    ids = json.loads((root/'usr/lib/chromapad/emmc/identifiers.json').read_text())
    require(ids['root_uuid'] == ROOT_UUID and ids['fat_uuid'] == FAT_UUID, 'Publisher identity mismatch')
    for name in ['vmlinuz-', 'initrd.img-']:
        require((root/'boot'/(name+ids['kernel'])).is_file(), 'Debian /boot missing')
    return {'generation': generation, 'bootargs': ' '.join(args), 'status': 'PASS'}


def phase(work, text):
    print(stamp(), text, flush=True)
    record(work/'status.json', {'utc': stamp(), 'phase': text, 'state': 'RUNNING'})
