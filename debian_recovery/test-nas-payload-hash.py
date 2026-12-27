import errno
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch
import nas_image
import nas_payload_hash as nas
import nas_repack_image as repack
import nas_request
import rolling_recovery as rolling


class NasHashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stage = Path(self.tmp.name)
        (self.stage / 'reports').mkdir()
        self.image = self.stage / 'image.img'
        self.image.write_bytes(bytes(1024))
        self.m = {'usb_disk_id': '1234abcd', 'usb_root_uuid': str(uuid.uuid4())}
        self.m['package_metadata'] = {'var/lib/dpkg/status': 'b' * 64}
        self.report = {'schema': 1, 'location': 'NAS', 'cleanup_complete': True,
                       'bytes': rolling.r.RAW_BYTES, 'root_uuid': rolling.b.ROOT_UUID,
                       'usb_root_uuid': self.m['usb_root_uuid'], 'sha256': 'a' * 64,
                       'package_metadata_verified': True, 'package_metadata_files': 1}

    def test_pad_refuses_nas_work_while_image_is_attached(self):
        with patch.object(rolling.b, 'run', return_value='/dev/loop0'), patch.object(rolling, 'nas_operation') as call:
            with self.assertRaisesRegex(RuntimeError, 'Unmount'):
                rolling.seal_image(self.image, self.stage, self.m)
            call.assert_not_called()

    def test_pad_validates_seal_identity_digest_cleanup_and_freshness(self):
        good = {**self.report, 'image_mtime_ns': self.image.stat().st_mtime_ns}
        with patch.object(rolling.b, 'run', return_value=''), patch.object(rolling.c, 'USB_BYTES', 1024):
            for key, value in [('cleanup_complete', False), ('bytes', 1), ('root_uuid', 'wrong'),
                               ('usb_root_uuid', 'wrong'), ('sha256', 'invalid'), ('image_mtime_ns', 1),
                               ('package_metadata_verified', False), ('package_metadata_files', 0)]:
                with self.subTest(key=key), patch.object(rolling, 'nas_operation', return_value={**good, key: value}):
                    with self.assertRaises(RuntimeError):
                        rolling.seal_image(self.image, self.stage, self.m)
            with patch.object(rolling, 'nas_operation', return_value=good):
                self.assertEqual(rolling.seal_image(self.image, self.stage, self.m), 'a' * 64)

    def test_old_nas_helper_is_refused_before_any_work(self):
        for report in ({'ready': True}, {'ready': True, 'image_operations': 99}):
            with patch.object(rolling, 'nas_operation', return_value=report):
                with self.assertRaisesRegex(RuntimeError, 'version differs'):
                    rolling.nas_preflight()

    def test_requests_are_bounded_and_cannot_add_fields(self):
        opened = {'schema': 1, 'operation': 'open', 'image_bytes': 1024 ** 3, 'image_inode': 1,
                  'start_sector': 1050624, 'sectors': 1000, 'usb_disk_id': '1234abcd',
                  'usb_root_uuid': str(uuid.uuid4()), 'root_uuid': str(uuid.uuid4()),
                  'raw_bytes': 4096, 'thorough': False}
        seal = {'schema': 1, 'operation': 'seal', 'package_metadata': {'var/lib/dpkg/status': 'a' * 64}}
        for request in (opened, seal, {'schema': 1, 'operation': 'check'}):
            self.assertEqual(nas_image.validate_request(request), request)
        for changed in ({**opened, 'command': 'id'}, {**opened, 'image_bytes': 0}, {**opened, 'thorough': 'yes'},
                        {**opened, 'start_sector': 2048}, {**opened, 'sectors': 1024 ** 3},
                        {**opened, 'usb_root_uuid': '../x'}, {**seal, 'path': '/etc'},
                        {**seal, 'package_metadata': {'../../etc/shadow': 'a' * 64}},
                        {'schema': 1, 'operation': 'unknown'}, {'schema': 1, 'operation': ['open']}, 'probe'):
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                nas_image.validate_request(changed)

    def test_dispatcher_exposes_only_fixed_operations(self):
        with patch.object(nas_request.nas_image, 'main') as main, \
                patch.object(nas_request.recreation, 'repack', return_value={}) as repacked, patch('builtins.print'):
            for name in ('probe', 'open', 'seal', 'check', 'release'):
                nas_request.dispatch({'operation': name})
                main.assert_called_with({'operation': name})
            nas_request.dispatch({'operation': 'plan'})
            repacked.assert_called_once_with({'operation': 'plan'})
            for request in ({'operation': 'shell'}, {'operation': ['open']}, {'command': 'id'}, 'probe'):
                with self.subTest(request=request), self.assertRaisesRegex(RuntimeError, 'Unknown NAS operation'):
                    nas_request.dispatch(request)
        with patch.object(nas_request.checksum.os, 'geteuid', return_value=0):
            with self.assertRaisesRegex(RuntimeError, 'argument'):
                nas_request.main(['rsync', '/etc'])

    def test_forced_command_runs_only_two_exact_commands(self):
        script = (Path(__file__).resolve().parents[1] / 'nas/forced-command.sh').read_text()
        line = next(x for x in script.splitlines() if x.startswith('run='))
        path = self.stage / 'forced.sh'
        path.write_text(script.replace(line, "run='echo RAN'"))
        def run(command):
            return subprocess.run(['sh', str(path)], env={**os.environ, 'SSH_ORIGINAL_COMMAND': command},
                                  capture_output=True, text=True)
        self.assertEqual(run('').stdout, 'RAN\n')
        self.assertEqual(run('rsync --server --daemon .').stdout, 'RAN rsync\n')
        for command in ('id', 'rsync --server --daemon . /etc', 'rsync --server --daemon --config=/tmp/x .',
                        'rsync --server . /', 'rsync --server --daemon .; id', ' '):
            with self.subTest(command=command):
                self.assertEqual((run(command).returncode, run(command).stdout), (126, ''))

    def test_image_symlinks_cannot_leave_the_mount(self):
        (self.stage / 'var').symlink_to('/var')
        with self.assertRaisesRegex(RuntimeError, 'Symlinked path'):
            nas_image.inside(self.stage, 'var/lib/chromapad-recovery')

    def test_sealing_requires_every_transfer_to_have_unmounted(self):
        with patch.object(nas_image, 'SESSION', self.stage / 'run/session.json'):
            with self.assertRaisesRegex(RuntimeError, 'No backup is open'):
                nas_image.load_session('open')
            nas_image.save_session({}, 'receiving')
            with self.assertRaisesRegex(RuntimeError, 'receiving'):
                nas_image.seal({'package_metadata': {}})

    def test_nas_storage_errors_stop_the_backup(self):
        bad = 'EXT4-fs error (device loop3): bad block'
        mark = [5, 'chromapad-backup monitoring abc']
        for messages, error in (([(4, bad), tuple(mark), (6, 'usb connected')], None),
                                ([tuple(mark), (6, bad)], 'storage errors'),
                                ([(6, 'usb connected')], 'messages were lost'),
                                ([(5, 'reused after a restart')], 'messages were lost')):
            with self.subTest(messages=messages), patch.object(nas_image, 'kernel_messages', return_value=messages):
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        nas_image.check_kernel(mark)
                else:
                    nas_image.check_kernel(mark)

    def test_unrecorded_kernel_marker_is_refused(self):
        log = self.stage / 'kmsg'
        log.touch()
        with patch.object(nas_image, 'KMSG', str(log)), patch.object(nas_image, 'kernel_messages', return_value=[]), \
                self.assertRaisesRegex(RuntimeError, 'kernel log is unavailable'):
            nas_image.kernel_mark()

    def test_sparse_reading_returns_the_exact_bytes(self):
        block = 1024 ** 2
        for layout in ([0], [1], [0, 1, 7], [3, 9], []):
            path = self.stage / 'sparse'
            with path.open('wb') as stream:
                stream.truncate(10 * block + 123)
                for index in layout:
                    stream.seek(index * block)
                    stream.write(os.urandom(block))
            with self.subTest(layout=layout), path.open('rb', buffering=0) as stream:
                blocks = nas.read_ahead(nas.payload_blocks(stream, path.stat().st_size, 3 * 4096))
                self.assertEqual(b''.join(blocks), path.read_bytes())

    def test_read_failure_during_read_ahead_is_not_hidden(self):
        def failing():
            yield b'good'
            raise OSError(errno.EIO, 'disk read failed')
        with self.assertRaisesRegex(OSError, 'disk read failed'):
            list(nas.read_ahead(failing()))

    def test_ssh_failure_or_missing_result_is_rejected(self):
        for returncode, stdout in [(1, ''), (0, ''), (0, 'NAS_RESULT {}\n')]:
            result = subprocess.CompletedProcess([], returncode, stdout, 'test diagnostic')
            with self.subTest(returncode=returncode, stdout=stdout), patch.object(rolling.subprocess, 'run', return_value=result):
                with self.assertRaises(RuntimeError):
                    rolling.nas_operation({'operation': 'probe'}, self.stage)
        command = None
        def remote(args, **kwargs):
            nonlocal command
            command = args
            self.assertEqual(json.loads(kwargs['input']), {'schema': 1, 'operation': 'probe'})
            return subprocess.CompletedProcess([], 0, 'NAS_RESULT {"schema":1,"location":"NAS","ready":true,"image_operations":1}\n', '')
        with patch.object(rolling.subprocess, 'run', side_effect=remote):
            rolling.nas_preflight()
        self.assertIn('StrictHostKeyChecking=yes', command)
        self.assertIn('BatchMode=yes', command)
        self.assertEqual(command[-1], '192.168.0.2')
        self.assertIn('chromapad-backup', command)
        self.assertNotIn('python3', command)

    def test_fixed_helper_bounds_recreation_requests(self):
        valid = {'schema': 1, 'operation': 'plan', 'image_bytes': 4 * 1024 ** 3,
                 'image_inode': 1, 'start_sector': 1050624, 'sectors': 4 * 1024 ** 3 // 512 - 1050624,
                 'usb_disk_id': '1234abcd', 'usb_root_uuid': str(uuid.uuid4()),
                 'root_uuid': str(uuid.uuid4()), 'raw_bytes': 2 * 1024 ** 3,
                 'manifest_sha256': 'a' * 64, 'root_sha256': 'b' * 64}
        self.assertEqual(repack.validate_request(valid), valid)
        running = {**valid, 'operation': 'repack', 'new_image_bytes': 3 * 1024 ** 3}
        self.assertEqual(repack.validate_request(running), running)
        for changed in ({**valid, 'shell': '/bin/sh'},
                        {**valid, 'manifest_sha256': 'bad'},
                        {**running, 'new_image_bytes': valid['image_bytes']},
                        {**valid, 'sectors': valid['image_bytes'] // 512}):
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                repack.validate_request(changed)

    def test_remote_rejects_changed_image_identity_and_geometry(self):
        header = bytearray(1024)
        header[510:512] = b'\x55\xaa'
        struct.pack_into('<I', header, 440, int(self.m['usb_disk_id'], 16))
        struct.pack_into('<II', header, 470, 1, 1)
        self.image.write_bytes(header)
        request = {'image_bytes': 1024, 'image_inode': self.image.stat().st_ino,
                   'usb_disk_id': self.m['usb_disk_id'], 'start_sector': 1, 'sectors': 1}
        with patch.object(nas, 'IMAGE', self.image):
            nas.image_identity(self.image, request)
            for key, value in [('image_bytes', 512), ('image_inode', 0), ('usb_disk_id', '00000000'),
                               ('start_sector', 2), ('sectors', 2)]:
                with self.subTest(key=key), self.assertRaises(RuntimeError):
                    nas.image_identity(self.image, {**request, key: value})

    def test_remote_hash_matches_sha256_and_rejects_unclean_payload(self):
        data = bytearray(8192)
        struct.pack_into('<I', data, 1028, 8)
        struct.pack_into('<HH', data, 1080, 0xef53, 1)
        root_uuid = str(uuid.uuid4())
        data[1128:1144] = uuid.UUID(root_uuid).bytes
        self.image.write_bytes(data)
        request = {'root_uuid': root_uuid, 'usb_root_uuid': self.m['usb_root_uuid'], 'raw_bytes': len(data)}
        self.assertEqual(nas.hash_file(self.image, request)['sha256'], hashlib.sha256(data).hexdigest())
        for field, value, error in [(1082, 0, 'not clean'), (1080, 0, 'not ext4')]:
            changed = bytearray(data)
            struct.pack_into('<H', changed, field, value)
            self.image.write_bytes(changed)
            with self.subTest(error=error), self.assertRaisesRegex(RuntimeError, error):
                nas.hash_file(self.image, request)
        self.image.unlink()
        self.image.symlink_to(self.stage / 'other')
        with self.assertRaises(RuntimeError):
            nas.hash_file(self.image, request)

    def test_metadata_content_detects_same_size_damage_and_added_files(self):
        database = self.stage/'var/lib/dpkg'
        (database/'info').mkdir(parents=True)
        (database/'status').write_text('Package: fixture\n')
        file = database/'info/fixture.list'
        file.write_text('/usr/bin/fixture\n')
        before = nas.package_metadata(self.stage)
        file.write_bytes(b'\0'*file.stat().st_size)
        with self.assertRaisesRegex(RuntimeError, 'NUL bytes'):
            nas.package_metadata(self.stage)
        file.write_text('/usr/bin/changed\n')
        self.assertNotEqual(before, nas.package_metadata(self.stage))
        (database/'info/added.list').write_text('/added\n')
        self.assertNotEqual(set(before), set(nas.package_metadata(self.stage)))

    def test_metadata_mount_is_cleaned_after_mismatch(self):
        request = {'raw_bytes': self.image.stat().st_size, 'root_uuid': str(uuid.uuid4())}
        def run(*args):
            if args[0] == 'blkid': return request['root_uuid']
            if 'BACK-FILE' in args: return str(self.image)
            return '/dev/loop-fixture'
        with patch.object(nas, 'run', side_effect=run), \
                patch.object(nas, 'package_metadata', return_value={'file':'actual'}), \
                patch.object(nas.subprocess, 'run') as calls:
            with self.assertRaisesRegex(RuntimeError, 'differs'):
                nas.verify_package_metadata(self.image, request, {'file':'expected'})
            self.assertEqual([c.args[0][0] for c in calls.call_args_list], ['mount','umount','losetup'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
