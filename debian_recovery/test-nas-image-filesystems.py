#!/usr/bin/python3
"""Explicit integration test: complete backups through the real NAS helper and rsync
protocol, using disposable image files and a local stand-in for ssh."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
import chromapad_recovery as r
import nas_payload_hash as nas
import recovery_build_common as c
import rolling_recovery as rolling
from recovery_build_common import b

HERE = Path(__file__).resolve().parent
RAW = 192 * 1024 ** 2
# Runs exactly what the installed forced command would, with fixture locations.
HELPER = '''import sys
from pathlib import Path
sys.path.insert(0, {here!r})
import nas_image, nas_payload_hash, nas_request
nas_payload_hash.IMAGE = Path({image!r})
nas_payload_hash.LOCK = Path({stage!r}) / 'nas.lock'
nas_image.SESSION = Path({stage!r}) / 'nas-run/session.json'
sys.exit(nas_request.main(sys.argv[1:]))
'''


def expect_failure(text, call, *args):
    try:
        call(*args)
    except RuntimeError as exc:
        assert text in str(exc), exc
    else:
        raise AssertionError('Expected failure: ' + text)


def main():
    b.require(os.geteuid() == 0, 'This file-backed integration test needs root for loop mounts')
    c.private()
    c.LOCAL = Path('/usr/local/lib/chromapad-recovery-builder').resolve()  # private USB prefix
    with tempfile.TemporaryDirectory(prefix='chromapad-nas-fixture-', dir='/var/tmp') as temp:
        stage = Path(temp)
        (stage / 'reports').mkdir()
        image, source, outside = stage / 'image.img', stage / 'source', stage / 'outside'
        outside.mkdir()
        c.configure_layout(1050624 * 512 + 2 * 1024 ** 3)
        with image.open('xb') as stream:
            stream.truncate(c.USB_BYTES)
        inode = image.stat().st_ino
        m = rolling.metadata()
        rolling.initialize(image, m)

        (stage / 'helper.py').write_text(HELPER.format(here=str(HERE), image=str(image), stage=str(stage)))
        forced = (HERE.parent / 'nas/forced-command.sh').read_text()
        line = next(x for x in forced.splitlines() if x.startswith('run='))
        (stage / 'forced.sh').write_text(forced.replace(
            line, "run='unshare --mount --propagation private " + sys.executable + ' -B ' + str(stage / 'helper.py') + "'"))
        (stage / 'bin').mkdir()
        fake = stage / 'bin/ssh'
        fake.write_text('#!/bin/sh\nwhile [ "$1" != 192.168.0.2 ]; do shift; done\nshift\n'
                        # A separate process, as on the real NAS: signals to ssh must not reach the helper.
                        'SSH_ORIGINAL_COMMAND="$*" sh ' + str(stage / 'forced.sh') + '\nexit $?\n')
        fake.chmod(0o755)
        os.environ['PATH'] = str(stage / 'bin') + ':' + os.environ['PATH']

        for folder in ('var/lib/dpkg/info', 'usr/lib/gcc', 'usr/bin', 'etc', 'home/cp', 'opt'):
            (source / folder).mkdir(parents=True)
        (source / 'var/lib/dpkg/status').write_text('Package: fixture\n')
        (source / 'usr/lib/gcc/cc1').write_text('compiler')
        (source / 'usr/bin/tool').write_bytes(os.urandom(3000))
        (source / 'home/cp/private').write_text('user data')
        (source / 'link').symlink_to('/etc/settings')
        (source / 'removed').write_text('deleted by the second update')

        def update(value, thorough=False, transfer=True):
            settings = source / 'etc/settings'
            settings.write_text(value)
            settings.chmod(0o640)
            os.chown(settings, 1000, 1000)
            os.setxattr(settings, 'user.backup-fixture', b'preserved')
            hard = source / 'etc/hardlink'
            hard.unlink(missing_ok=True)
            os.link(settings, hard)
            usage = rolling.open_image(image, stage, m, thorough)
            assert usage['free'] > 0
            if transfer:
                rolling.copy_system(source, rolling.SAVED, stage / 'reports/rsync.txt', checksum=thorough)
                rolling.verify_system_copy(source, rolling.SAVED, stage)
            m['package_metadata'] = nas.package_metadata(source)

        def saved_contents(check):
            with c.usb_image(stage, image=image) as (fat, root):
                payload = root / 'opt/chromapad-recovery/root.ext4'
                manifest = {'schema': 2, 'root_payload': {'file': 'root.ext4', 'encoding': 'raw', 'bytes': RAW,
                            'raw_bytes': RAW, 'sha256': m['sha'], 'raw_sha256': m['sha']}}
                restored = stage / 'restored.ext4'
                with restored.open('wb') as stream:
                    r.stream_payload(payload.parent, manifest, stream.fileno())  # the real restore engine
                assert hashlib.sha256(restored.read_bytes()).hexdigest() == m['sha']
                b.command('e2fsck', '-f', '-n', restored, stdout=subprocess.DEVNULL)
                loop = b.run('losetup', '--find', '--show', '--read-only', restored)
                point = stage / 'restored'
                point.mkdir(exist_ok=True)
                mounts = []
                try:
                    b.command('mount', '-t', 'ext4', '-o', 'ro,noload', loop, point)
                    mounts.append((loop, point))
                    check(point, root)
                finally:
                    b.cleanup_image(restored, [loop], mounts)
                restored.unlink()

        with patch.object(r, 'RAW_BYTES', RAW):
            rolling.nas_preflight()
            for iteration in (1, 2):
                update('version ' + str(iteration), thorough=iteration == 1)
                m['sha'] = rolling.seal_image(image, stage, m)
                # Once verified, the saved system can no longer be changed or resealed.
                expect_failure('sealed', lambda: rolling.seal_image(image, stage, m))
                expect_failure('copy failed', lambda: rolling.copy_system(source, rolling.SAVED, stage / 'reports/late.txt'))
                # The pad's packaging stage writes through its own mount, then the NAS checks it.
                with c.usb_image(stage, True, image=image) as (fat, root):
                    (root / 'opt/chromapad-recovery/manifest.json').write_text('from the pad')
                    (fat / 'recovery-arm.json').write_text('armed')
                assert rolling.nas_image_operation(image, {'operation': 'check'}, stage)['filesystems_clean']

                def check(saved, root):
                    file = saved / 'etc/settings'
                    assert file.read_text() == 'version ' + str(iteration)
                    assert file.stat().st_mode & 0o777 == 0o640 and file.stat().st_uid == 1000
                    assert os.getxattr(file, 'user.backup-fixture') == b'preserved'
                    assert os.path.samefile(file, saved / 'etc/hardlink')
                    assert os.readlink(saved / 'link') == '/etc/settings'
                    assert (saved / 'usr/lib/gcc/cc1').exists() and not (root / 'usr/lib/gcc').exists()
                    assert (saved / 'home/cp/private').exists() and not (root / 'home/cp/private').exists()
                    assert (root / 'usr/bin/tool').read_bytes() == (source / 'usr/bin/tool').read_bytes()
                    assert (saved / 'removed').exists() == (iteration == 1)
                saved_contents(check)
                (source / 'removed').unlink(missing_ok=True)
                assert image.stat().st_ino == inode
            print('PASS: two complete backups, boot disarm, restore engine, metadata and links', flush=True)

            # Content hidden behind an unchanged size and time is repaired by a checksum run.
            tool = source / 'usr/bin/tool'
            before = tool.stat()
            tool.write_bytes(os.urandom(before.st_size))
            os.utime(tool, ns=(before.st_atime_ns, before.st_mtime_ns))
            update('version 3', thorough=True)
            m['sha'] = rolling.seal_image(image, stage, m)
            rolling.nas_image_operation(image, {'operation': 'check'}, stage)
            def same_tool(saved, root):
                assert (saved / 'usr/bin/tool').read_bytes() == tool.read_bytes()
            saved_contents(same_tool)
            print('PASS: content recovery', flush=True)

            # A symlink in the saved system must not let the pad write elsewhere on the NAS.
            (source / 'escape').symlink_to(outside)
            update('version 4')
            (source / 'escape').unlink()
            (source / 'escape').mkdir()
            (source / 'escape/file').write_text('contained')
            update('version 5')
            escape = subprocess.run([*rolling.rsync_command(rolling.SAVED), str(source / 'escape') + '/',
                                     rolling.SAVED + '/../../outside/'], capture_output=True)
            assert not list(outside.iterdir()), 'rsync escaped the saved filesystem'
            print('PASS: confinement (traversal exit %d)' % escape.returncode, flush=True)

            # Damaged package metadata is refused.
            expect_failure('metadata differs', lambda: rolling.seal_image(
                image, stage, {**m, 'package_metadata': {'var/lib/dpkg/status': 'a' * 64}}))
            assert not b.run('losetup', '-j', image)
            print('PASS: failed verification cleans up', flush=True)

            # Kill a transfer as systemd would, then confirm and resume it.
            (source / 'bulk').mkdir()
            for index in range(300):
                (source / 'bulk' / str(index)).write_bytes(os.urandom(200000))
            update('version 6', transfer=False)
            child = subprocess.Popen([*rolling.rsync_command(rolling.SAVED), '--bwlimit=20000', str(source) + '/', rolling.SAVED + '/'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            assert child.poll() is None, 'Copy finished before it could be interrupted'
            child.send_signal(signal.SIGTERM)
            child.wait()
            # Ask the helper directly: only it can wait for its own unmount.
            assert rolling.nas_operation({'operation': 'release'})['released']

            # If the helper itself is killed, loops are freed but the copy is not trusted.
            update('version 6', transfer=False)
            child = subprocess.Popen([*rolling.rsync_command(rolling.SAVED), '--bwlimit=5000', str(source) + '/', rolling.SAVED + '/'],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            helper = b.run('pgrep', '-f', str(stage / 'helper.py') + ' rsync$').split()
            assert helper, 'Helper not found'
            for pid in helper:
                os.kill(int(pid), signal.SIGKILL)
            child.wait(timeout=30)
            deadline = time.monotonic() + 15
            while b.run('losetup', '-j', image) and time.monotonic() < deadline:
                time.sleep(0.2)
            assert not b.run('losetup', '-j', image), 'Loop devices leaked after the helper was killed'
            expect_failure('receiving', lambda: rolling.release_image(image))
            print('PASS: killed helper leaves no loop devices and is not reported as clean', flush=True)
            update('version 6')
            difference = b.run(*rolling.rsync_command(rolling.SAVED), '--checksum', '--dry-run', '--itemize-changes',
                               str(source) + '/', rolling.SAVED + '/')
            assert not b.comparison_result(difference)['blocking'], difference
            print('PASS: interrupted transfer released cleanly and resumed without content differences', flush=True)

            # Losing the pad during sealing must stop the NAS work and free the image.
            rolling.open_image(image, stage, m, False)
            request = json.dumps({'schema': 1, 'operation': 'seal', 'package_metadata': m['package_metadata']})
            child = subprocess.Popen([*rolling.SSH, rolling.NAS], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True)
            child.stdin.write(request)
            child.stdin.close()
            child.stdout.readline()
            child.stdout.close()
            child.wait(timeout=60)
            assert child.returncode != 0
            assert rolling.nas_operation({'operation': 'release'})['released']
        assert not b.run('losetup', '-j', image)
        print('PASS: abandoned NAS work stops and releases the image', flush=True)


if __name__ == '__main__':
    main()
