#!/usr/bin/python3
"""Install the committed revision on the pad, or return to the previous one.

Installs into new versioned folders and then switches two links, so the
previous version stays complete. Never starts a backup or touches the image.
"""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

REPO = Path(__file__).resolve().parent
LIB = Path('/usr/local/lib')
UNIT = Path('/etc/systemd/system/chromapad-backup.service')
LOCK = Path('/run/lock/chromapad-rolling-backup.lock')
BUILDER, CONTROLLER = 'chromapad-recovery-builder', 'chromapad-backup-promoter'
CONTROLLER_FILES = ('README.md', 'chromapad-backup.service', 'printer_lifecycle.py', 'rolling_backup.py',
                    'recreate_recovery_image.py', 'update_factory_recovery_img.sh')


def require(ok, message):
    if not ok:
        raise SystemExit('Not installed: ' + message)


def run(*args):
    return subprocess.check_output([str(x) for x in args], cwd=REPO, text=True).strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract(tree, target, names=()):
    """Copy committed files only; working-tree edits are never installed."""
    data = subprocess.check_output(['git', 'archive', tree, *names], cwd=REPO)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(target, filter='data')


def add_private_inputs(target, installed):
    """Carry this pad's private inputs over, accepting only the pinned contents."""
    for name, expected in json.loads((target / 'private-inputs.json').read_text()).items():
        source = installed / name
        require(source.is_file() and digest(source) == expected, 'private input is missing or changed: ' + name)
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target / name)


def write_manifest(target):
    files = {str(p.relative_to(target)): digest(p) for p in sorted(target.rglob('*')) if p.is_file()}
    (target / 'tool-manifest.json').write_text(json.dumps(
        {'kind': 'chromapad-recovery-builder-tools', 'schema': 1, 'files': files}, indent=2) + '\n')


def point(lib, name, target):
    require((lib / target).is_dir(), 'missing version folder: ' + target)
    pending = lib / ('.' + name + '.new')
    pending.unlink(missing_ok=True)
    pending.symlink_to(target)
    os.replace(pending, lib / name)


def switch(lib, builder, controller, unit):
    # Builder first: the new controller needs it, and no backup can be running.
    point(lib, BUILDER, builder)
    point(lib, CONTROLLER, controller)
    shutil.copyfile(lib / controller / 'chromapad-backup.service', unit)
    unit.chmod(0o644)


def stage(lib, revision):
    builder, controller = (lib / (name + '-' + revision) for name in (BUILDER, CONTROLLER))
    previous = {name: os.readlink(lib / name) for name in (BUILDER, CONTROLLER)}
    require(not builder.exists() and not controller.exists(), 'this revision already has a version folder')
    try:
        builder.mkdir()
        controller.mkdir()
        extract('HEAD:debian_recovery', builder)
        add_private_inputs(builder, lib / BUILDER)
        write_manifest(builder)
        extract('HEAD', controller, CONTROLLER_FILES)
        (controller / 'previous-version.json').write_text(json.dumps(previous, indent=2) + '\n')
    except BaseException:
        shutil.rmtree(builder, ignore_errors=True)
        shutil.rmtree(controller, ignore_errors=True)
        raise
    return builder.name, controller.name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rollback', action='store_true', help='return to the version installed before this one')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'run with sudo')
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    os.umask(0o022)
    with LOCK.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            require(False, 'a backup is running')
        if args.rollback:
            record = LIB / CONTROLLER / 'previous-version.json'
            require(record.is_file(), 'the installed version does not record a previous one')
            previous = json.loads(record.read_text())
            builder, controller = previous[BUILDER], previous[CONTROLLER]
        else:
            require(not run('git', 'status', '--porcelain'), 'commit or discard local changes first')
            subprocess.run([sys.executable, '-B', REPO / 'tests/run_unit_tests.py'], check=True)
            builder, controller = stage(LIB, run('git', 'rev-parse', '--short=12', 'HEAD'))
        switch(LIB, builder, controller, UNIT)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    print('Installed ' + builder + ' and ' + controller)
    print('Next: sudo ' + str(REPO / 'update_factory_recovery_img.sh') + ' --plan')


if __name__ == '__main__':
    main()
