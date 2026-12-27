"""Root-owned forced-command dispatcher for bounded ChromaPad NAS operations."""
import json
import os
import sys

import nas_image
import nas_payload_hash as checksum
import nas_repack_image as recreation


def dispatch(request):
    operation = request.get('operation') if type(request) is dict else None
    if operation in ('plan', 'repack'):
        print('REPACK_RESULT ' + json.dumps(recreation.repack(request)), flush=True)
    elif type(operation) is str and operation in nas_image.FIELDS:
        nas_image.main(request)
    else:
        raise RuntimeError('Unknown NAS operation')


def main(arguments):
    checksum.require(os.geteuid() == 0, 'NAS dispatcher requires root')
    if arguments == ['rsync']:
        nas_image.prepare()
        return nas_image.serve_rsync()
    checksum.require(not arguments, 'Unknown NAS dispatcher argument')
    raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    checksum.require(len(raw) <= 2 * 1024 * 1024, 'Request exceeds input limit')
    try:
        request = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise RuntimeError('Invalid JSON request') from None
    dispatch(request)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
