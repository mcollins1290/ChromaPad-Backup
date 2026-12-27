#!/bin/sh
# The only program the pad's SSH key can start. The requested command is compared
# with one exact string and is never executed or passed on.
set -eu
run='/usr/bin/sudo -n /usr/bin/unshare --mount --propagation private /usr/bin/python3 /usr/local/libexec/chromapad-backup/nas_request.py'
case "${SSH_ORIGINAL_COMMAND:-}" in
    '') exec $run ;;
    'rsync --server --daemon .') exec $run rsync ;;
    *) echo 'Command not permitted' >&2; exit 126 ;;
esac
