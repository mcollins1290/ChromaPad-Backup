"""Maintain a sparse root filesystem inside one bootable recovery image.

Only regular image files are writable targets. The existing restore engine,
guarded boot and touchscreen remain shared with the earlier recovery builder.
"""
import contextlib
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import stat
import struct
import time
import subprocess
import uuid

import chromapad_debian_backup as b
import chromapad_recovery as r
import recovery_build_common as c
import nas_image
import nas_payload_hash as nas


@contextlib.contextmanager
def timed(stage, name):
    """Record inclusive wall time, including failed phases, using a monotonic clock."""
    if os.environ.get('CHROMAPAD_BACKUP_TIMINGS') != '1':
        yield
        return
    started_utc = b.stamp()
    start = time.monotonic()
    status = 'FAILED'
    print(f'TIMING_START {name}', flush=True)
    try:
        yield
        status = 'OK'
    finally:
        seconds = round(time.monotonic() - start, 3)
        print(f'TIMING_END {name} status={status} seconds={seconds:.3f}', flush=True)
        # Diagnostics must never mask a backup failure or prevent service cleanup.
        try:
            path = stage / 'reports/phase-timings.json'
            report = json.loads(path.read_text()) if path.exists() else {
                'schema': 1, 'duration_clock': 'monotonic',
                'note': 'Durations are inclusive; nested phases must not be added together.',
                'phases': []}
            report['phases'].append({'name': name, 'started_utc': started_utc,
                                     'seconds': seconds, 'status': status})
            pending = path.with_suffix('.pending')
            b.record(pending, report)
            os.replace(pending, path)
        except Exception as exc:
            print(f'TIMING_REPORT_ERROR {name}: {exc}', flush=True)


def module(filename):
    spec = importlib.util.spec_from_file_location(filename.replace('-', '_'), c.LOCAL / filename)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


def metadata():
    fat = uuid.uuid4().hex[:8].upper()
    return {'usb_root_uuid': str(uuid.uuid4()), 'usb_fat_uuid': fat[:4] + '-' + fat[4:],
            'usb_disk_id': uuid.uuid4().hex[:8], 'root_uuid': b.ROOT_UUID,
            'fat_uuid': b.FAT_UUID, 'cid': b.CID}


def require_regular(path, size=None):
    info = path.lstat()
    b.require(stat.S_ISREG(info.st_mode) and not path.is_symlink(), 'Not a regular image file: ' + str(path))
    if size is not None:
        b.require(info.st_size == size, 'Unexpected image length: ' + str(path))
    return info


def initialize(image, m):
    """Format only the two verified partitions of the owned USB image file."""
    require_regular(image, c.USB_BYTES)
    b.require(not b.run('losetup', '-j', image), 'Recovery image already has loop devices')
    prefix = bytearray((c.LOCAL / 'assets/usb-prefix.bin').read_bytes())
    b.require(len(prefix) == 1048576 and prefix[510:512] == b'\x55\xaa', 'Invalid USB boot prefix')
    struct.pack_into('<I', prefix, 440, int(m['usb_disk_id'], 16))
    for i, geometry in enumerate(c.LEGACY_USB_PARTS):
        b.require(struct.unpack_from('<II', prefix, 446 + i * 16 + 8) == tuple(geometry), 'USB prefix layout differs')
    struct.pack_into('<II', prefix, 470, *c.USB_PARTS[1])
    with image.open('r+b', buffering=0) as f:
        f.write(prefix)
        os.fsync(f.fileno())
    for i, (start, sectors) in enumerate(c.USB_PARTS):
        loop = b.run('losetup', '--find', '--show', '--offset', start * 512,
                     '--sizelimit', sectors * 512, image)
        try:
            b.require(b.run('losetup', '-n', '-O', 'BACK-FILE', loop) == str(image), 'Wrong format loop')
            if i == 0:
                b.command('mkfs.vfat', '-F', '32', '-i', m['usb_fat_uuid'].replace('-', ''), '-n', 'CP_RECOVERY', loop)
            else:
                b.command('mkfs.ext4', '-F', '-E', 'nodiscard,lazy_itable_init=0,lazy_journal_init=0',
                          '-U', m['usb_root_uuid'], '-L', 'CP_RECOVERY', '-m', '1', loop)
        finally:
            b.cleanup_image(image, [loop], [])


def clear_child(parent, name):
    """Remove one explicitly named generated child, never a mounted directory."""
    b.require(Path(name).name == name and name not in ('.', '..'), 'Unsafe generated filename')
    path = parent / name
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        b.require(not path.is_mount(), 'Generated directory is mounted')
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


NAS = '192.168.0.2'
SSH = ['ssh', '-T', '-l', 'chromapad-backup', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
       '-o', 'StrictHostKeyChecking=yes', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
# "::system" is the only module of a single-use rsync daemon chrooted into the
# saved filesystem on the NAS. Only file lists and changed files cross the network.
SAVED = NAS + '::system'


def nas_operation(request, stage=None):
    request = {'schema': 1, **request}
    result = subprocess.run([*SSH, NAS], input=json.dumps(request, separators=(',', ':')) + '\n',
                            text=True, capture_output=True, timeout=3600)
    if stage is not None:
        (stage / 'reports' / ('nas-' + request['operation'] + '.txt')).write_text(result.stdout + result.stderr)
    for line in result.stdout.splitlines():
        if not line.startswith('NAS_RESULT '):
            print(line, flush=True)
    b.require(result.returncode == 0, 'NAS operation ' + request['operation'] + ' failed: ' + result.stderr[-2000:])
    records = [line.removeprefix('NAS_RESULT ') for line in result.stdout.splitlines()
               if line.startswith('NAS_RESULT ')]
    b.require(len(records) == 1, 'Missing or ambiguous NAS result')
    report = json.loads(records[0])
    b.require(report.get('schema') == 1 and report.get('location') == 'NAS', 'Invalid NAS report')
    return report


def nas_preflight():
    report = nas_operation({'operation': 'probe'})
    b.require(report.get('ready') is True, 'NAS is not ready')
    b.require(report.get('image_operations') == nas_image.VERSION,
              'NAS helper version differs; run nas/install-backup-access.sh from this revision on the NAS')


def nas_image_operation(image, request, stage=None):
    """Hand the detached image to the NAS, then confirm the pad sees its changes."""
    b.require(not b.run('losetup', '-j', image), 'Unmount the pad image before NAS work')
    require_regular(image, c.USB_BYTES)
    with image.open('rb') as stream:
        os.fsync(stream.fileno())
    report = nas_operation(request, stage)
    b.require(report.get('cleanup_complete') is True, 'NAS cleanup was not confirmed')
    with image.open('rb') as stream:
        # NFS revalidates on open. Drop cached pages too, so later mounts read the NAS copy.
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        b.require(os.fstat(stream.fileno()).st_mtime_ns == report.get('image_mtime_ns'),
                  'The pad does not see the NAS copy of the image')
    return report


def open_image(image, stage, m, thorough):
    """Repair journals, disarm the boot partition and prepare the image on the NAS."""
    info = require_regular(image, c.USB_BYTES)
    start, sectors = c.USB_PARTS[1]
    return nas_image_operation(image, {
        'operation': 'open', 'image_bytes': info.st_size, 'image_inode': info.st_ino,
        'start_sector': start, 'sectors': sectors, 'usb_disk_id': m['usb_disk_id'],
        'usb_root_uuid': m['usb_root_uuid'], 'root_uuid': b.ROOT_UUID, 'raw_bytes': r.RAW_BYTES,
        'thorough': thorough}, stage)


def release_image(image):
    return nas_image_operation(image, {'operation': 'release'})


def seal_image(image, stage, m):
    """Refresh the recovery environment and verify the saved system, all on the NAS."""
    b.require(bool(m.get('package_metadata')), 'Source package metadata pins are missing')
    report = nas_image_operation(image, {'operation': 'seal', 'package_metadata': m['package_metadata']}, stage)
    b.require(report.get('bytes') == r.RAW_BYTES
              and report.get('package_metadata_verified') is True
              and report.get('package_metadata_files') == len(m['package_metadata'])
              and report.get('root_uuid') == b.ROOT_UUID and report.get('usb_root_uuid') == m['usb_root_uuid']
              and isinstance(report.get('sha256'), str) and re.fullmatch('[0-9a-f]{64}', report['sha256']),
              'NAS payload checksum report does not match this image')
    b.record(stage / 'reports/payload-hash.json', report)
    return report['sha256']


def rsync_command(destination):
    remote = ['-e', ' '.join(SSH)] if '::' in str(destination) else []
    return [*b.RSYNC, *remote]


def copy_system(source, destination, log_path, checksum=False):
    """Copy with content checksums when recovering an unverified image."""
    with log_path.open('w') as log:
        result = subprocess.run([*rsync_command(destination), *(['--checksum'] if checksum else []), '--stats', str(source).rstrip('/') + '/',
                                 str(destination) + '/'], stdout=log, stderr=subprocess.STDOUT)
    b.require(result.returncode == 0, 'System file copy failed')


def verify_system_copy(source, destination, stage):
    """Allow one convergence copy, then require the same complete comparison.

    This detects source changes during the copy, which alter size or mtime. A
    preceding checksum copy already compared contents; do not read them all again.
    """
    for attempt in range(2):
        comparison = b.comparison_result(b.run(
            *rsync_command(destination), '--dry-run', '--itemize-changes',
            str(source).rstrip('/') + '/', str(destination) + '/'))
        b.record(stage / 'reports/root-comparison.json', comparison)
        if not comparison['blocking']:
            return
        if attempt == 0:
            b.record(stage / 'reports/root-comparison-before-retry.json', comparison)
            b.phase(stage, 'Source changed during copy; retrying once with the same verification')
            copy_system(source, destination, stage / 'reports/rsync-retry.txt')
    b.require(False, 'Source changed during the final copy after one retry')


def capture(image, stage, m, printer_context):
    """Update the embedded filesystem; never create another NAS image."""
    inputs = stage / 'inputs'
    inputs.mkdir()
    (stage / 'payload').mkdir()
    reference = json.loads((c.LOCAL / 'protected-reference.json').read_text())
    source = Path('/')
    with timed(stage, 'printer_stop_capture_and_restart'), printer_context():
        identity = b.source_identity()
        with timed(stage, 'protected_firmware_checks'):
            for start, end in b.RANGES:
                b.require(b.digest(identity['disk'], start, end - start) == reference[f'{start}:{end}'],
                          'Protected firmware reference differs')
            for suffix in ('boot0', 'boot1'):
                b.require(b.digest(identity['disk'] + suffix) == reference[suffix], 'Hardware boot reference differs')
        with timed(stage, 'application_pause_and_resume'), b.quiesced(stage):
            b.phase(stage, 'Consistent system copy to the NAS; application writers are paused')
            with timed(stage, 'consistent_rsync'):
                copy_system(source, SAVED, stage / 'reports/rsync-final.txt',
                            checksum=m.get('verify_source_contents', False))
            with timed(stage, 'boot_files_copy'):
                bootfat = inputs / 'fat'
                bootfat.mkdir()
                b.command('rsync', '-rt', '--delete', '--modify-window=1', '/boot/emmc/', str(bootfat) + '/')
            with timed(stage, 'root_comparison'):
                verify_system_copy(source, SAVED, stage)
            with timed(stage, 'boot_validation_and_inputs'):
                # The comparison just proved the saved copy matches this paused source.
                b.require(not b.run('rsync', '-rcn', '--delete', '--itemize-changes', '/boot/emmc/', str(bootfat) + '/'), 'Boot copy differs')
                boot = b.validate_boot(bootfat, source)
                b.require(b.source_identity() == identity, 'Source boot changed during backup')
                helpers = source / 'usr/lib/chromapad/emmc'
                shutil.copytree(helpers, inputs / 'helpers')
                m['kernel'] = json.loads((helpers / 'identifiers.json').read_text())['kernel']
                shutil.copytree(bootfat / 'debian' / boot['generation'], inputs / 'emmc-boot')
                shutil.copyfile(source / 'boot' / ('initrd.img-' + m['kernel']), inputs / 'initrd.raw')
                b.require((source / 'usr/lib/python3/dist-packages/PIL/Image.py').is_file(), 'Recovery display library missing')
                policy = source / 'etc/tmpfiles.d/chromapad-nginx-logs.conf'
                b.require(policy.is_file() and 'd /var/log/nginx 0755 root adm -' in policy.read_text(), 'nginx log recovery policy missing')
                m['package_metadata'] = nas.package_metadata(source)
            b.record(stage / 'reports/source-package-metadata.json',
                     {'status': 'PASS', 'files': len(m['package_metadata']),
                      'source_content_checksums': bool(m.get('verify_source_contents'))})
        b.record(stage / 'reports/source.json', identity)
    # Klipper and application services are restored before offline work.
    b.phase(stage, 'Refreshing the recovery environment and verifying the saved system on the NAS')
    with timed(stage, 'nas_seal'):
        checksum = seal_image(image, stage, m)
    m['backup_sha256'] = checksum
    b.record(stage / 'reports/root-payload.json', {'encoding': 'raw', 'file': 'root.ext4',
             'bytes': r.RAW_BYTES, 'sha256': checksum, 'raw_bytes': r.RAW_BYTES, 'raw_sha256': checksum})
    for name in ('usb-boot.cmd', 'usb-prefix.bin'):
        shutil.copyfile(c.LOCAL / 'assets' / name, inputs / name)
    guard = (c.LOCAL / 'probe-emmc-guard.sh').read_text().replace('38327d56-529b-498f-8b1a-e81b534bfeb9', m['usb_root_uuid'])
    needle = 'probe_cid=$(cat "$probe_device/cid")'
    b.require(guard.count(needle) == 1, 'Unexpected recovery guard template')
    guard = guard.replace(needle, needle + '\n[ "$probe_cid" = ' + b.CID + ' ] || fail "Target CID mismatch"')
    (stage / 'recovery-emmc-guard.sh').write_text(guard)
    b.command('sh', '-n', stage / 'recovery-emmc-guard.sh')
    b.record(stage / 'reports/base-built.json', {'status': 'PASS', 'rolling': True})
    b.record(stage / 'reports/inputs.json', {'status': 'PASS', 'source_root_sha256': checksum})


def finish(image, stage, m):
    with timed(stage, 'recovery_configuration_and_packaging'):
        module('build-recovery-config.py').configure(stage, m, image=image, rolling=True)
    with timed(stage, 'layout_audit'):
        module('audit-recovery-layout.py').audit(stage, m, image=image)
    with timed(stage, 'image_validation'):
        module('validate-recovery-image.py').validate(
            stage, m, image=image,
            check_filesystems=lambda: nas_image_operation(image, {'operation': 'check'}, stage))
    with timed(stage, 'launcher_smoke'):
        module('smoke-recovery-launcher.py').smoke(stage, m, image=image)
    b.require(not b.run('losetup', '-j', image), 'Recovery image still mounted')
    from recovery_artifacts import publish_artifacts
    publish_artifacts(stage)
    manifest = json.loads((stage / 'payload/manifest.json').read_text())
    return {'status': 'VERIFIED_ROLLING_RECOVERY_IMAGE', 'image': str(image),
            'build_id': m['build_id'], 'bytes': image.stat().st_size,
            'manifest_sha256': b.digest(stage / 'payload/manifest.json'),
            'root_sha256': manifest['root_payload']['raw_sha256'],
            'automatic_restore': True, 'physical_restore_performed': False}
