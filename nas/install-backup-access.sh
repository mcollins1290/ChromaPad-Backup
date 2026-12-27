#!/bin/sh
set -eu

ACCOUNT=chromapad-backup
HOME_DIR=/var/lib/chromapad-backup
HELPER_DIR=/usr/local/libexec/chromapad-backup
DISPATCHER=$HELPER_DIR/nas_request.py
SUDOERS=/etc/sudoers.d/chromapad-backup-checksum
FORCED=$HELPER_DIR/forced-command.sh

if [ "$(id -u)" -ne 0 ] || [ "$#" -ne 2 ]; then
    echo "Usage: sudo $0 CHROMAPAD_IP PUBLIC_KEY_FILE" >&2
    exit 2
fi

SOURCE_IP=$1
KEY_FILE=$2
case "$SOURCE_IP" in
    *[!0-9.]*|'') echo "CHROMAPAD_IP must be an IPv4 address" >&2; exit 2 ;;
esac
[ -f "$KEY_FILE" ] && [ ! -L "$KEY_FILE" ] || { echo "Public key file is unsafe" >&2; exit 2; }
KEY=$(sed -n '1p' "$KEY_FILE")
[ "$(wc -l < "$KEY_FILE")" -eq 1 ] || { echo "Public key file must contain exactly one key" >&2; exit 2; }
printf '%s\n' "$KEY" | ssh-keygen -l -f - >/dev/null
case "$KEY" in ssh-ed25519\ *) ;; *) echo "An Ed25519 public key is required" >&2; exit 2 ;; esac

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SOURCE_DIR=$SCRIPT_DIR/../debian_recovery
for name in nas_request.py nas_image.py nas_payload_hash.py nas_repack_image.py; do
    [ -f "$SOURCE_DIR/$name" ] && [ ! -L "$SOURCE_DIR/$name" ] || { echo "NAS helper source is missing or unsafe: $name" >&2; exit 2; }
done
for program in /usr/bin/python3 /usr/bin/sudo /usr/bin/unshare /usr/sbin/losetup /usr/sbin/blkid /usr/bin/mount /usr/bin/umount /usr/sbin/visudo \
    /usr/bin/rsync /usr/sbin/e2fsck /usr/sbin/mkfs.ext4 /usr/sbin/fsck.vfat /usr/sbin/fstrim /usr/bin/journalctl; do
    [ -x "$program" ] || { echo "Missing required program: $program" >&2; exit 1; }
done

if ! id "$ACCOUNT" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$HOME_DIR" --create-home --shell /bin/sh "$ACCOUNT"
fi
usermod --lock --home "$HOME_DIR" --shell /bin/sh "$ACCOUNT"
install -d -o root -g root -m 0755 "$HELPER_DIR"
for name in nas_request.py nas_image.py nas_payload_hash.py nas_repack_image.py; do
    install -o root -g root -m 0644 "$SOURCE_DIR/$name" "$HELPER_DIR/$name"
done
install -o root -g root -m 0755 "$SCRIPT_DIR/forced-command.sh" "$FORCED"
install -d -o "$ACCOUNT" -g "$ACCOUNT" -m 0700 "$HOME_DIR" "$HOME_DIR/.ssh"

AUTH_TMP=$(mktemp "$HOME_DIR/.ssh/authorized_keys.XXXXXX")
SUDO_TMP=$(mktemp /etc/sudoers.d/chromapad-backup.XXXXXX)
trap 'rm -f "$AUTH_TMP" "$SUDO_TMP"' EXIT HUP INT TERM
printf 'from="%s",restrict,command="%s" %s\n' "$SOURCE_IP" "$FORCED" "$KEY" > "$AUTH_TMP"
chown "$ACCOUNT:$ACCOUNT" "$AUTH_TMP"
chmod 0600 "$AUTH_TMP"
mv -f "$AUTH_TMP" "$HOME_DIR/.ssh/authorized_keys"

# sudo matches these arguments exactly: none, or the single word "rsync".
RUN="/usr/bin/unshare --mount --propagation private /usr/bin/python3 $DISPATCHER"
printf '%s ALL=(root) NOPASSWD: %s, %s rsync\n' "$ACCOUNT" "$RUN" "$RUN" > "$SUDO_TMP"
chmod 0440 "$SUDO_TMP"
/usr/sbin/visudo -cf "$SUDO_TMP"
chown root:root "$SUDO_TMP"
mv -f "$SUDO_TMP" "$SUDOERS"

echo "Installed fixed image helper and forced-key access for $ACCOUNT from $SOURCE_IP"
echo "Effective SSH policy (review pubkeyauthentication, allowusers and denyusers):"
sshd -T -C "user=$ACCOUNT,host=192.168.0.2,addr=$SOURCE_IP" | \
    grep -E '^(pubkeyauthentication|passwordauthentication|kbdinteractiveauthentication|allowusers|denyusers) ' || true
