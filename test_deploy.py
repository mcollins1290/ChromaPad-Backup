import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import deploy


class DeployTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = Path(tmp.name)
        self.unit = self.lib / 'unit.service'
        (self.lib / 'old-builder').mkdir()
        (self.lib / 'old-builder/secret').write_text('private')
        (self.lib / 'old-controller').mkdir()
        (self.lib / 'old-controller/chromapad-backup.service').write_text('old unit')
        (self.lib / deploy.BUILDER).symlink_to('old-builder')
        (self.lib / deploy.CONTROLLER).symlink_to('old-controller')
        self.pin = hashlib.sha256(b'private').hexdigest()

    def extract(self, tree, target, names=()):
        if names:
            (target / 'chromapad-backup.service').write_text('new unit')
        else:
            (target / 'tool.py').write_text('code')
            (target / 'private-inputs.json').write_text(json.dumps({'secret': self.pin}))

    def test_install_and_rollback_switch_complete_versions(self):
        with patch.object(deploy, 'extract', side_effect=self.extract):
            builder, controller = deploy.stage(self.lib, 'abc')
        self.assertEqual(os.readlink(self.lib / deploy.BUILDER), 'old-builder')
        deploy.switch(self.lib, builder, controller, self.unit)
        installed = self.lib / deploy.BUILDER
        manifest = json.loads((installed / 'tool-manifest.json').read_text())['files']
        self.assertEqual(set(manifest), {'tool.py', 'secret', 'private-inputs.json'})
        self.assertEqual(manifest['secret'], self.pin)
        self.assertEqual(self.unit.read_text(), 'new unit')
        previous = json.loads((self.lib / deploy.CONTROLLER / 'previous-version.json').read_text())
        deploy.switch(self.lib, previous[deploy.BUILDER], previous[deploy.CONTROLLER], self.unit)
        self.assertEqual(os.readlink(self.lib / deploy.BUILDER), 'old-builder')
        self.assertEqual(self.unit.read_text(), 'old unit')

    def test_changed_private_input_installs_nothing(self):
        (self.lib / 'old-builder/secret').write_text('tampered')
        with patch.object(deploy, 'extract', side_effect=self.extract), self.assertRaisesRegex(SystemExit, 'private input'):
            deploy.stage(self.lib, 'abc')
        self.assertFalse(list(self.lib.glob('*-abc')))
        self.assertEqual(os.readlink(self.lib / deploy.BUILDER), 'old-builder')


if __name__ == '__main__':
    unittest.main(verbosity=2)
