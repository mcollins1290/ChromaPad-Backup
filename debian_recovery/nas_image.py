"""NAS-side work on the one fixed recovery image: open, receive files, seal, check.

Each operation locks, mounts and unmounts the image itself, inside the private
mount namespace created by the forced command. A root-only session file links
the operations of one backup. The pad can never choose a path or a program.
"""
import contextlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time

import nas_payload_hash as h

VERSION = 1
SESSION = Path('/run/chromapad-backup/session.json')
FAT = (2048, 1048576)
IDENTITY = {'image_bytes', 'image_inode', 'start_sector', 'sectors', 'usb_disk_id',
            'usb_root_uuid', 'root_uuid', 'raw_bytes'}
FIELDS = {'probe': set(), 'open': IDENTITY | {'thorough'}, 'seal': {'package_metadata'},
          'check': set(), 'release': set()}
TOOLS = ('losetup', 'blkid', 'mount', 'umount', 'unshare', 'rsync', 'e2fsck', 'mkfs.ext4',
         'fsck.vfat', 'fstrim', 'sync')
KMSG = '/dev/kmsg'
STORAGE_ERRORS = (r'I/O error|lost async page write|critical space allocation error|'
                  r'failed to convert unwritten extents|EXT4-fs (?:error|warning)|'
                  r'EXT4-fs.*(?:Aborting journal|Remounting filesystem read-only)')
# Chrooted into the saved filesystem: no path or symlink can reach the NAS itself.
RSYNC_CONFIG = """use chroot = yes
uid = 0
gid = 0
numeric ids = yes
munge symlinks = no
max connections = 1
lock file = {folder}/rsync.lock
log file = {folder}/rsync.log
[system]
path = {path}
read only = no
write only = no
list = no
"""
# Development tools and translations that booting and restoring never use.
RUNTIME_OMITTED = ('/usr/src/***', '/usr/share/doc/***', '/usr/share/man/***', '/var/cache/*',
                   '/usr/lib/gcc/***', '/usr/libexec/gcc/***', '/usr/lib/arm-none-eabi/***',
                   '/usr/lib/avr/***', '/usr/include/***', '/usr/share/nodejs/***',
                   '/usr/local/lib/node_modules/***', '/opt/microsoft/***',
                   '/usr/share/locale/***', '/usr/share/i18n/***')


def validate_request(request):
    h.require(type(request) is dict and request.get('schema') == 1, 'Invalid request schema')
    operation = request.get('operation')
    h.require(type(operation) is str and operation in FIELDS
              and set(request) == FIELDS[operation] | {'schema', 'operation'}, 'Invalid request fields')
    if operation == 'open':
        h.validate_identity(request)
        h.require(type(request['thorough']) is bool, 'Invalid thorough flag')
        h.require(request['start_sector'] >= sum(FAT), 'Partitions overlap')
    elif operation == 'seal':
        h.validate_metadata(request['package_metadata'])
    return request


def command(*args, **kwargs):
    # stdout carries the protocol, so tool output goes to stderr.
    kwargs.setdefault('stdout', 2)
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def say(text):
    print(text, flush=True)


@contextlib.contextmanager
def locked(wait=600):
    """Wait for the previous operation to finish flushing and unmounting."""
    with h.LOCK.open('a') as lock:
        deadline = time.monotonic() + wait
        while True:
            try:
                h.fcntl.flock(lock, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
                break
            except BlockingIOError:
                h.require(time.monotonic() < deadline, 'Another NAS operation is still running')
                time.sleep(0.5)
        yield


def load_session(*states):
    h.require(SESSION.is_file() and not SESSION.is_symlink(), 'No backup is open on the NAS')
    session = json.loads(SESSION.read_text())
    h.require(session['state'] in states, 'Unexpected NAS backup state: ' + session['state'])
    return session


def save_session(session, state):
    session['state'] = state
    SESSION.parent.mkdir(mode=0o700, exist_ok=True)
    pending = SESSION.with_suffix('.pending')
    pending.write_text(json.dumps(session))
    os.replace(pending, SESSION)


def kernel_messages():
    """Return (sequence, text) for every message still in the kernel's buffer."""
    messages = []
    descriptor = os.open(KMSG, os.O_RDONLY | os.O_NONBLOCK)
    try:
        while True:
            try:
                record = os.read(descriptor, 16384)
            except BlockingIOError:
                return messages
            except BrokenPipeError:
                continue  # Overwritten while reading; the next read continues.
            header, _, text = record.decode(errors='replace').partition(';')
            messages.append((int(header.split(',')[1]), text.split('\n', 1)[0]))
    finally:
        os.close(descriptor)


def kernel_mark():
    """Mark the start of monitoring in the kernel's own buffer.

    The journal is not used: its size and age limits can drop kernel messages."""
    mark = 'chromapad-backup monitoring ' + os.urandom(8).hex()
    with open(KMSG, 'wb', buffering=0) as stream:
        # Without the newline, the kernel withholds it until the next message.
        stream.write(('<6>' + mark + '\n').encode())
    found = [sequence for sequence, text in kernel_messages() if text == mark]
    h.require(len(found) == 1, 'NAS kernel log is unavailable; cannot monitor storage errors')
    return [found[0], mark]


def check_kernel(mark):
    messages = kernel_messages()
    h.require(tuple(mark) in messages, 'NAS kernel messages were lost during the backup; cannot rule out storage errors')
    errors = [text for sequence, text in messages
              if sequence > mark[0] and re.search(STORAGE_ERRORS, text, re.IGNORECASE)]
    h.require(not errors, 'NAS kernel reported storage errors: ' + '\n'.join(errors[:5]))


RELEASED = set()


def wait_detached():
    """The kernel may free loop devices slightly after the last unmount."""
    deadline = time.monotonic() + 15
    while h.run('losetup', '-j', h.IMAGE):
        h.require(time.monotonic() < deadline, 'NAS image is still attached to a loop device')
        time.sleep(0.2)


@contextlib.contextmanager
def attached(path, start=None, sectors=None, writable=False):
    args = ['losetup', '--find', '--show']
    if start is not None:
        args += ['--offset', start * 512, '--sizelimit', sectors * 512]
    if not writable:
        args.append('--read-only')
    loop = h.run(*args, path)
    try:
        h.require(h.run('losetup', '-n', '-O', 'BACK-FILE', loop) == str(path), 'Wrong loop backing file')
        yield loop
    finally:
        if loop in RELEASED:
            RELEASED.discard(loop)  # The kernel frees it at unmount.
        else:
            command('losetup', '-d', loop)


@contextlib.contextmanager
def mounted(loop, uuid=None, writable=False, kind='ext4'):
    if uuid is not None:
        h.require(h.run('blkid', '-p', '-c', '/dev/null', '-s', 'UUID', '-o', 'value', loop) == uuid,
                  'Wrong filesystem UUID')
    options = 'nosuid,nodev,noexec,' + ('rw,noatime' if writable else 'ro' + (',noload' if kind == 'ext4' else ''))
    point = Path(tempfile.mkdtemp(prefix='chromapad-nas-image-'))
    active = False
    try:
        command('mount', '-t', kind, '-o', options, loop, point)
        active = True
        # Detach when the mount goes away, even if this helper is killed outright.
        command('losetup', '-d', loop)
        RELEASED.add(loop)
        yield point
    finally:
        if active:
            command('umount', point)
        point.rmdir()


@contextlib.contextmanager
def recovery_root(session, writable=False):
    with attached(h.IMAGE, session['start_sector'], session['sectors'], writable) as loop, \
            mounted(loop, session['usb_root_uuid'], writable) as root:
        yield root


def inside(root, relative):
    """The image's own symlinks must never lead this helper outside the mount."""
    path = root / relative
    h.require(path.resolve() == path, 'Symlinked path inside the image: ' + relative)
    return path


def payload_path(root, session):
    payload = inside(root, 'opt/chromapad-recovery') / 'root.ext4'
    info = payload.lstat()
    h.require(h.stat.S_ISREG(info.st_mode) and info.st_size == session['raw_bytes'], 'Unsafe saved filesystem')
    return payload


def repair(tool, *args):
    """Automatic journal replay and safe repairs only; anything else stops the backup."""
    result = subprocess.run([tool, *map(str, args)], stdout=2)
    h.require(result.returncode in (0, 1), tool + ' found damage that needs manual inspection')


def finish_writes():
    """Flush the unmounted image, then make later reads come from the disks."""
    with h.IMAGE.open('rb') as stream:
        os.fsync(stream.fileno())
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def clear_child(parent, name):
    path = parent / name
    if path.is_dir() and not path.is_symlink():
        h.require(not path.is_mount(), 'Generated directory is mounted')
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def result(**values):
    wait_detached()
    return {'schema': 1, 'location': 'NAS', 'cleanup_complete': True,
            'image_mtime_ns': h.IMAGE.stat().st_mtime_ns, **values}


def probe():
    with locked(wait=0):
        wait_detached()
        kernel_mark()
    return {'schema': 1, 'ready': True, 'location': 'NAS', 'image_operations': VERSION}


def open_image(request):
    session = {key: request[key] for key in IDENTITY}
    h.image_identity(h.IMAGE, session)
    wait_detached()
    session['kernel_mark'] = kernel_mark()
    # A cleanly unmounted filesystem needs only a journal check here. Both are
    # checked completely before the backup can succeed.
    force = ['-f'] if request['thorough'] else []
    with attached(h.IMAGE, *FAT, writable=True) as loop:
        repair('fsck.vfat', '-a', loop)
        with mounted(loop, writable=True, kind='vfat') as fat:
            for name in ('recovery-arm.json', 'recovery-release.json', 'AUTOMATIC-RESTORE.txt'):
                clear_child(fat, name)
    with attached(h.IMAGE, session['start_sector'], session['sectors'], writable=True) as loop:
        repair('e2fsck', *force, '-p', loop)
        with mounted(loop, session['usb_root_uuid'], writable=True) as root:
            inside(root, 'opt/chromapad-recovery').mkdir(parents=True, exist_ok=True)
            payload = inside(root, 'opt/chromapad-recovery') / 'root.ext4'
            if not os.path.lexists(payload):
                with payload.open('xb') as stream:
                    stream.truncate(session['raw_bytes'])
                command('mkfs.ext4', '-q', '-F', '-E', 'nodiscard,lazy_itable_init=0,lazy_journal_init=0',
                        '-U', session['root_uuid'], '-L', 'CP_DEBIAN_EMMC', '-m', '1', payload)
            repair('e2fsck', *force, '-p', payload_path(root, session))
            usage = shutil.disk_usage(root)
    finish_writes()
    save_session(session, 'open')
    return result(used=usage.used, free=usage.free)


def serve_rsync():
    """Run one rsync session on stdin/stdout, confined to the saved filesystem."""
    with locked():
        session = load_session('open')
        h.image_identity(h.IMAGE, session)
        # Stays 'receiving' unless every unmount succeeds, which blocks sealing.
        save_session(session, 'receiving')
        with recovery_root(session, writable=True) as root:
            with attached(payload_path(root, session), writable=True) as loop, \
                    mounted(loop, session['root_uuid'], writable=True) as saved:
                config = SESSION.with_name('rsyncd.conf')
                config.write_text(RSYNC_CONFIG.format(path=saved, folder=SESSION.parent))
                code = subprocess.run(['rsync', '--server', '--daemon', '--config=' + str(config), '.']).returncode
        wait_detached()
        save_session(session, 'open')
    return code


def runtime_copy(source, root, log=2):
    """Refresh the bootable recovery environment; /home and /root stay in the saved system."""
    rules = ['--include=/home/cp/', '--include=/home/cp/.ssh/***',
             '--include=/home/cp/.bashrc', '--include=/home/cp/.profile',
             '--include=/home/cp/.bash_logout', '--exclude=/home/cp/*',
             '--exclude=/root/*', '--exclude=/opt/chromapad-recovery/***',
             '--exclude=/var/lib/chromapad-recovery/***']
    # Sender-only hides let --delete remove these from older recovery runtimes.
    # Ordinary excludes would protect the stale copies on the receiver instead.
    rules += ['--filter=H ' + path for path in RUNTIME_OMITTED]
    command('rsync', '-aHAXx', '--numeric-ids', '--delete', '--stats', *rules,
            str(source) + '/', str(root) + '/', stdout=log)
    state = inside(root, 'var/lib/chromapad-recovery')
    state.mkdir(parents=True, exist_ok=True)
    for child in list(state.iterdir()):
        clear_child(state, child.name)


def seal(request):
    session = load_session('open')
    h.image_identity(h.IMAGE, session)
    with recovery_root(session, writable=True) as root:
        payload = payload_path(root, session)
        with attached(payload, writable=True) as loop, \
                mounted(loop, session['root_uuid'], writable=True) as saved:
            say('NAS: reclaiming unused blocks')
            command('fstrim', saved)
            command('mount', '-o', 'remount,ro', saved)
            say('NAS: refreshing the recovery environment')
            runtime_copy(saved, root)
        payload = payload_path(root, session)
        say('NAS: checking the saved filesystem')
        command('e2fsck', '-f', '-n', payload)
        for child in list(payload.parent.iterdir()):
            if child.name != payload.name:
                clear_child(payload.parent, child.name)
        h.require(shutil.disk_usage(root).free > 768 * 1024 ** 2,
                  'Recovery image needs 768 MiB free for boot backup and metadata')
        command('sync', '-f', root)
    finish_writes()
    with recovery_root(session) as root:
        payload = payload_path(root, session)
        say('NAS: checksumming the saved filesystem')
        report = h.hash_file(payload, session)
        metadata = h.verify_package_metadata(payload, session, request['package_metadata'])
    check_kernel(session['kernel_mark'])
    save_session(session, 'sealed')
    return result(**report, package_metadata_verified=True, package_metadata_files=len(metadata))


def check():
    """Complete read-only filesystem checks after the pad's final writes."""
    session = load_session('sealed')
    h.image_identity(h.IMAGE, session)
    finish_writes()
    with attached(h.IMAGE, *FAT) as loop:
        command('fsck.vfat', '-n', loop)
    with attached(h.IMAGE, session['start_sector'], session['sectors']) as loop:
        command('e2fsck', '-f', '-n', loop)
    check_kernel(session['kernel_mark'])
    SESSION.unlink()
    return result(filesystems_clean=True)


def release():
    """After a cancel: confirm all completed writes were unmounted and flushed."""
    session = load_session('open', 'sealed')
    h.image_identity(h.IMAGE, session)
    finish_writes()
    check_kernel(session['kernel_mark'])
    report = result(released=True)
    SESSION.unlink()
    return report


def stop_when_abandoned():
    """Interrupt this operation if the pad disconnects, so cleanup starts promptly."""
    def watch():
        poll = select.poll()
        poll.register(1, 0)  # POLLERR/POLLHUP are always reported.
        while not poll.poll(1000):
            pass
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=watch, daemon=True).start()


def prepare():
    h.require(os.geteuid() == 0, 'NAS helper requires root')
    os.umask(0o077)
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    for name in TOOLS:
        h.require(shutil.which(name), 'Missing NAS tool: ' + name)
    def interrupted(number, frame):
        for item in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(item, signal.SIG_IGN)  # Do not interrupt cleanup.
        raise RuntimeError('NAS operation interrupted by signal ' + str(number))
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, interrupted)


def main(request):
    request = validate_request(request)
    prepare()
    stop_when_abandoned()
    operation = request['operation']
    if operation == 'probe':
        report = probe()
    else:
        with locked():
            report = {'open': lambda: open_image(request), 'seal': lambda: seal(request),
                      'check': check, 'release': release}[operation]()
    # Never publish a successful result until all mounts and loops are gone.
    say('NAS_RESULT ' + json.dumps(report))
