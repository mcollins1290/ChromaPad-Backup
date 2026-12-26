"""Identity checks, checksum and package comparison for the one fixed NAS image."""
import contextlib
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import queue
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid

IMAGE = Path('/media/raid1/coprint/coprint-debian.img')
LOCK = Path('/run/lock/chromapad-payload-hash.lock')


def validate_identity(request):
    """Bound every field that selects or sizes part of the one fixed image."""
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


def validate_metadata(metadata):
    require(type(metadata) is dict and 1 <= len(metadata) <= 10000, 'Invalid package metadata')
    for name, digest in metadata.items():
        path = Path(name)
        require(not path.is_absolute() and '..' not in path.parts
                and name.startswith('var/lib/dpkg/'), 'Invalid metadata path')
        require(type(digest) is str and len(digest) == 64
                and all(c in '0123456789abcdef' for c in digest), 'Invalid metadata digest')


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


def payload_blocks(stream, size, block=4 * 1024 ** 2):
    """Yield the file's exact bytes, without reading unallocated space from disk."""
    zeros = bytes(block)
    fd, position = stream.fileno(), 0
    while position < size:
        try:
            data = os.lseek(fd, position, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno != errno.ENXIO:
                raise
            data = size
        while position < data:
            count = min(block, data - position)
            yield zeros if count == block else bytes(count)
            position += count
        if position >= size:
            return
        end = os.lseek(fd, position, os.SEEK_HOLE)
        while position < end:
            value = os.pread(fd, min(block, end - position), position)
            require(bool(value), 'Short NAS payload read')
            yield value
            position += len(value)


def read_ahead(blocks, depth=4):
    """Read the next blocks while the current one is being hashed."""
    pending, stopped = queue.Queue(depth), threading.Event()

    def put(item):
        while not stopped.is_set():
            try:
                return pending.put(item, timeout=0.5)
            except queue.Full:
                pass

    def reader():
        try:
            for value in blocks:
                put((value, None))
                if stopped.is_set():
                    return
            put((None, None))
        except BaseException as exc:
            put((None, exc))
    worker = threading.Thread(target=reader, daemon=True)
    worker.start()
    try:
        while True:
            value, problem = pending.get()
            if problem is not None:
                raise problem
            if value is None:
                return
            yield value
    finally:
        stopped.set()
        worker.join()


def hash_file(payload, request):
    info = payload.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size == request['raw_bytes'], 'Invalid NAS payload file')
    value = hashlib.sha256()
    done, next_report = 0, 1024 ** 3
    start, cpu = time.monotonic(), time.process_time()
    with payload.open('rb', buffering=0) as stream:
        check_superblock(os.pread(stream.fileno(), 4096, 0), request)
        with contextlib.closing(read_ahead(payload_blocks(stream, info.st_size))) as blocks:
            for block in blocks:
                value.update(block)
                done += len(block)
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
