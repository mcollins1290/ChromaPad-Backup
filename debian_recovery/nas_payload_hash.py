"""Fixed NAS helper: accept one bounded JSON request and inspect one fixed image."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid

IMAGE = Path('/media/raid1/coprint/coprint-debian.img')
LOCK = Path('/run/lock/chromapad-payload-hash.lock')
HASH_KEYS = {'schema', 'operation', 'image_bytes', 'image_inode', 'start_sector', 'sectors',
             'usb_disk_id', 'usb_root_uuid', 'root_uuid', 'raw_bytes', 'package_metadata'}


def validate_request(request):
    """Reject extra capabilities and unbounded input before using privileged tools."""
    require(type(request) is dict and request.get('schema') == 1, 'Invalid request schema')
    operation = request.get('operation')
    expected = {'schema', 'operation'} if operation == 'probe' else HASH_KEYS
    require(operation in ('probe', 'hash') and set(request) == expected, 'Invalid request fields')
    if operation == 'probe':
        return request
    for name in ('image_bytes', 'image_inode', 'start_sector', 'sectors', 'raw_bytes'):
        require(type(request[name]) is int and request[name] > 0, 'Invalid numeric field: ' + name)
    require(request['image_bytes'] <= 128 * 1024 ** 3 and request['raw_bytes'] <= 128 * 1024 ** 3,
            'Request size exceeds limit')
    require(request['start_sector'] + request['sectors'] <= request['image_bytes'] // 512,
            'Partition exceeds image')
    require(type(request['usb_disk_id']) is str and len(request['usb_disk_id']) == 8
            and all(c in '0123456789abcdef' for c in request['usb_disk_id']), 'Invalid disk ID')
    for name in ('usb_root_uuid', 'root_uuid'):
        try:
            require(str(uuid.UUID(request[name])) == request[name], 'Invalid UUID: ' + name)
        except (ValueError, TypeError, AttributeError):
            raise RuntimeError('Invalid UUID: ' + name) from None
    metadata = request['package_metadata']
    require(type(metadata) is dict and 1 <= len(metadata) <= 10000, 'Invalid package metadata')
    for name, digest in metadata.items():
        path = Path(name)
        require(type(name) is str and not path.is_absolute() and '..' not in path.parts
                and name.startswith('var/lib/dpkg/'), 'Invalid metadata path')
        require(type(digest) is str and len(digest) == 64
                and all(c in '0123456789abcdef' for c in digest), 'Invalid metadata digest')
    return request


def package_metadata(root):
    """Content pins for dpkg's text databases; NUL bytes are never valid here."""
    root = Path(root).resolve()
    database = root / 'var/lib/dpkg'
    require((database / 'status').is_file() and (database / 'status').stat().st_size > 0
            and (database / 'info').is_dir(), 'Package database is missing')
    files = [database / name for name in ('status', 'status-old', 'arch', 'available', 'diversions', 'diversions-old',
                                         'statoverride', 'statoverride-old') if (database / name).exists()]
    for name in ('info', 'alternatives', 'triggers', 'updates'):
        folder = database / name
        if folder.exists():
            files.extend(p for p in folder.iterdir() if p.is_file())
    result = {}
    for path in sorted(files):
        require(not path.is_symlink() and path.resolve().is_relative_to(root), 'Unsafe package metadata path')
        value = hashlib.sha256()
        with path.open('rb') as stream:
            while block := stream.read(1024 ** 2):
                require(b'\0' not in block, 'NUL bytes in package metadata: ' + str(path.relative_to(root)))
                value.update(block)
        result[str(path.relative_to(root))] = value.hexdigest()
    return result


def verify_package_metadata(payload, request, expected=None):
    """Mount the clean saved filesystem read-only and inspect actual disk data."""
    info = payload.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size == request['raw_bytes']
            and payload.resolve() == payload, 'Unsafe saved metadata filesystem')
    point = Path(tempfile.mkdtemp(prefix='chromapad-nas-metadata-'))
    loop, mounted = None, False
    try:
        loop = run('losetup', '--find', '--show', '--read-only', payload)
        require(run('losetup', '-n', '-O', 'BACK-FILE', loop) == str(payload), 'Wrong metadata loop')
        require(run('blkid', '-p', '-c', '/dev/null', '-s', 'UUID', '-o', 'value', loop) == request['root_uuid'],
                'Wrong metadata filesystem UUID')
        subprocess.run(['mount', '-t', 'ext4', '-o', 'ro,noload,nosuid,nodev,noexec', loop, str(point)], check=True)
        mounted = True
        actual = package_metadata(point)
        if expected is not None and actual != expected:
            changed = sorted(name for name in set(actual) | set(expected) if actual.get(name) != expected.get(name))
            raise RuntimeError('Saved package metadata differs from the paused source: ' + ', '.join(changed[:10]))
        return actual
    finally:
        if mounted:
            subprocess.run(['umount', str(point)], check=True)
        if loop:
            subprocess.run(['losetup', '-d', loop], check=True)
        point.rmdir()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args):
    return subprocess.check_output([str(x) for x in args], text=True).strip()


def image_identity(image, request):
    info = image.lstat()
    require(image == IMAGE and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            'Not the configured regular NAS image')
    require(info.st_size == request['image_bytes'] and info.st_ino == request['image_inode'],
            'NAS image identity differs from the pad')
    with image.open('rb') as stream:
        mbr = stream.read(512)
    require(mbr[510:] == b'\x55\xaa' and mbr[478:510] == bytes(32), 'Invalid NAS image MBR')
    require(format(struct.unpack_from('<I', mbr, 440)[0], '08x') == request['usb_disk_id'],
            'NAS image disk ID differs')
    require(struct.unpack_from('<II', mbr, 470) == (request['start_sector'], request['sectors']),
            'NAS recovery partition differs')
    return info


def check_superblock(data, request):
    require(len(data) >= 2048, 'Missing payload superblock')
    require(struct.unpack_from('<H', data, 1080)[0] == 0xef53, 'Payload is not ext4')
    require(str(uuid.UUID(bytes=data[1128:1144])) == request['root_uuid'], 'Payload UUID differs')
    require(struct.unpack_from('<H', data, 1082)[0] & 1, 'Payload filesystem is not clean')
    blocks = struct.unpack_from('<I', data, 1028)[0]
    if struct.unpack_from('<I', data, 1120)[0] & 0x80:
        blocks |= struct.unpack_from('<I', data, 1360)[0] << 32
    require(blocks * (1024 << struct.unpack_from('<I', data, 1048)[0]) == request['raw_bytes'],
            'Payload filesystem geometry differs')


def hash_file(payload, request):
    info = payload.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size == request['raw_bytes'], 'Invalid NAS payload file')
    value = hashlib.sha256()
    done, next_report = 0, 1024 ** 3
    start, cpu = time.monotonic(), time.process_time()
    with payload.open('rb', buffering=0) as stream:
        while block := stream.read(4 * 1024 ** 2):
            if done == 0:
                check_superblock(block, request)
            value.update(block)
            done += len(block)
            require(done <= request['raw_bytes'], 'Payload grew during hashing')
            if done >= next_report:
                print(f'Checking saved root on NAS: {done // 1024 ** 2} MiB', flush=True)
                next_report += 1024 ** 3
    after = payload.stat()
    require((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) ==
            (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'Payload changed during hashing')
    require(done == request['raw_bytes'], 'Short NAS payload read')
    return {'schema': 1, 'location': 'NAS', 'bytes': done, 'sha256': value.hexdigest(),
            'root_uuid': request['root_uuid'], 'usb_root_uuid': request['usb_root_uuid'],
            'seconds': round(time.monotonic() - start, 3),
            'cpu_seconds': round(time.process_time() - cpu, 3)}


def hash_image(request):
    with LOCK.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = image_identity(IMAGE, request)
        require(not run('losetup', '-j', IMAGE), 'NAS image already has loop devices')
        point = Path(tempfile.mkdtemp(prefix='chromapad-nas-hash-'))
        loop, mounted = None, False
        try:
            loop = run('losetup', '--find', '--show', '--read-only', '--offset',
                       request['start_sector'] * 512, '--sizelimit', request['sectors'] * 512, IMAGE)
            require(run('losetup', '-n', '-O', 'BACK-FILE', loop) == str(IMAGE), 'Wrong NAS loop backing file')
            require(run('blkid', '-p', '-c', '/dev/null', '-s', 'UUID', '-o', 'value', loop) ==
                    request['usb_root_uuid'], 'Wrong NAS recovery filesystem UUID')
            subprocess.run(['mount', '-t', 'ext4', '-o', 'ro,noload,nosuid,nodev,noexec', loop, str(point)], check=True)
            mounted = True
            bundle = point / 'opt/chromapad-recovery'
            require(bundle.resolve() == bundle, 'Symlinked NAS payload directory')
            result = hash_file(bundle / 'root.ext4', request)
            metadata = verify_package_metadata(bundle / 'root.ext4', request, request.get('package_metadata'))
            result.update(package_metadata_verified=True, package_metadata_files=len(metadata))
            after = image_identity(IMAGE, request)
            require((before.st_size, before.st_mtime_ns, before.st_ctime_ns) ==
                    (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'NAS image changed during hashing')
        finally:
            # A failed unmount must fail the job and retain the diagnostic path.
            if mounted:
                subprocess.run(['umount', str(point)], check=True)
            if loop:
                subprocess.run(['losetup', '-d', loop], check=True)
            point.rmdir()
        result['cleanup_complete'] = True
        return result


def main(request):
    require(os.geteuid() == 0, 'NAS helper requires root')
    request = validate_request(request)
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    for name in ('losetup', 'blkid', 'mount', 'umount', 'unshare'):
        require(shutil.which(name), 'Missing NAS tool: ' + name)
    def interrupted(number, frame):
        raise RuntimeError('NAS checksum interrupted by signal ' + str(number))
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, interrupted)
    if request['operation'] == 'probe':
        with LOCK.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(not run('losetup', '-j', IMAGE), 'NAS image already has loop devices')
        result = {'schema': 1, 'ready': True, 'location': 'NAS'}
    else:
        require(request['operation'] == 'hash', 'Unknown NAS operation')
        result = hash_image(request)
    # Never publish a successful digest until all remote mounts/loops are gone.
    print('NAS_HASH_RESULT ' + json.dumps(result), flush=True)


if __name__ == '__main__':
    raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    require(len(raw) <= 2 * 1024 * 1024, 'Request exceeds input limit')
    try:
        request = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise RuntimeError('Invalid JSON request') from None
    main(request)
