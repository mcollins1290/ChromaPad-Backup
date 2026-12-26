# ChromaPad rolling Debian backup

Backs up the configured Debian ChromaPad into one bootable recovery image on the
NAS, `/media/raid1/coprint/coprint-debian.img`, updated in place. Writing that
image to a USB drive and booting it restores the matching pad automatically.

NAS paths, addresses and device checks are specific to this pad and NAS.

## Use

Finish printing and turn the heaters off, then on the pad:

```sh
sudo ./update_factory_recovery_img.sh          # start, then follow the log
sudo ./update_factory_recovery_img.sh --plan   # check readiness only
sudo ./update_factory_recovery_img.sh --logs   # reconnect to the log
sudo ./update_factory_recovery_img.sh --status
```

Ctrl+C closes the log viewer; the backup continues. To cancel a backup, run
`sudo systemctl stop chromapad-backup.service`.

A backup has succeeded only when the log shows `BACKUP_COMPLETE_PRINTERS_RESTORED`
and `coprint-debian.json` says `READY`. Rehome before printing afterwards. The
image is unusable while it is being updated, and after a failed or cancelled run
until a later run succeeds. No previous generation is kept.

`coprint.img` is a link to the Debian image. The first run switches it from the
stock image only after verification, and never modifies the stock image.

### Restore

Write `coprint.img` to a USB drive with at least the image's capacity.
**Booting that USB overwrites the matching pad's eMMC without asking.** It checks
the device and the saved system first, shows progress on the touchscreen, and
reads the restored system back. When it offers shutdown, shut down, remove the
USB and cold-boot. Diagnostics are kept on the USB in `/var/lib/chromapad-recovery`.

## How a backup works

| Step | Where |
| --- | --- |
| Check the printers are idle, the pad's identity, the NAS and free space | Pad |
| Disarm the image, replay journals, grow it if needed (`nas_open`) | NAS |
| Stop active printer services and pause other writers | Pad |
| Copy changes, then compare the whole system again | Pad to NAS |
| Restart the printers | Pad |
| Trim, refresh the recovery environment, check and checksum the saved system (`nas_seal`) | NAS |
| Build boot files and the restore toolchain; test them | Pad, over NFS |
| Check both finished filesystems | NAS |

The NAS mounts the image itself, so only file lists and changed files cross the
network. The pad and NAS never have the image mounted at the same time.

**Finding changes.** Routine runs compare size and modified time. The first run
and the run after a failure compare all file contents, because a failed write can
leave a file with the right size and time but the wrong data. This happened in
October 2026. The comparison after the copy looks for changes made during it; one
extra copy is allowed, then remaining differences fail the backup.

**Cancelling.** A cancelled run is recorded as `CANCELLED`, and the next run stays
quick, only if the pad and the NAS both confirm the image was unmounted and
flushed without kernel storage errors. Otherwise it is `FAILED`. A content check
that was already due stays due.

**Other safeguards.** Package database files are compared by SHA-256 with the
paused source. Kernel storage errors on either machine stop publication. The
checksum of the saved system is verified again by the restore, before writing and
by reading back the eMMC.

**What is saved.** Everything on the root filesystem except mounts, temporary
files, logs and caches listed in `EXCLUDES` (`chromapad_debian_backup.py`). The
separate recovery environment also omits compilers, Node packages, PowerShell,
documentation and translations (`RUNTIME_OMITTED` in `nas_image.py`); a restore
still brings them back.

Reports, including `phase-timings.json`, are in `coprint/backup-info`. Nested
timings overlap, so do not add them up. To turn timing off, set
`Environment=CHROMAPAD_BACKUP_TIMINGS=0` with `systemctl edit chromapad-backup.service`.

## Install or update

The pad and NAS parts must come from the same revision. If they differ, `--plan`
and backups stop before changing anything.

**NAS.** Put the pad's public key in a one-line file. From a checkout, run:

```sh
sudo ./nas/install-backup-access.sh 192.168.0.7 /path/to/chromapad-key.pub
```

This creates the locked `chromapad-backup` account, root-owned helpers in
`/usr/local/libexec/chromapad-backup`, and a sudo rule for them. The pad's key can
only be used from the pad's address and can only start two things: one bounded JSON
request, or a single-use rsync daemon confined by chroot to the mounted saved
system. It cannot open a shell or choose a program or path. If sshd uses
`AllowUsers`, it must include `chromapad-backup@192.168.0.7`.

**Pad.** From a clean checkout, when no backup is running:

```sh
sudo python3 deploy.py             # install the committed revision
sudo python3 deploy.py --rollback  # return to the previous version
```

It runs the unit tests, installs into new folders under `/usr/local/lib`, carries
over the three private build inputs after checking their pinned hashes, and then
switches. Rolling back across a change to the NAS helper needs the matching
helper on the NAS too.

**Kernel updates.** The pad boots a payload from the eMMC FAT partition, not
`/boot/vmlinuz-*`. Install `debian_recovery/chromapad-emmc-kernel-postinst` as
`/etc/kernel/postinst.d/zz-chromapad-emmc-boot` to publish it after kernel installs.

## Shrink the image

The image grows automatically but never shrinks. To rebuild the last `READY`
snapshot in a smaller container on the NAS:

```sh
cd /usr/local/lib/chromapad-backup-promoter
sudo python3 recreate_recovery_image.py        # report the proposed size
sudo python3 recreate_recovery_image.py --run
```

The current image stays in place until the replacement is verified. If interrupted
during publication, inspect `.coprint-debian-recreation.json` before retrying.

## Tests

```sh
python3 tests/run_unit_tests.py
```

These use temporary files and mocked services, and need Pillow, rsync and DejaVu
Sans. Two more need root, loop devices and the installed private inputs. They use
only disposable images under `/var/tmp`:

```sh
cd debian_recovery && sudo python3 -B test-nas-image-filesystems.py  # NAS protocol, restore, cancelling
sudo python3 test_recreate_filesystems.py                            # shrink and growth
```

Source layout and private inputs are described in [`debian_recovery/`](debian_recovery/README.md).
