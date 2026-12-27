# ChromaPad rolling Debian backup

These files are the pad-side launcher and backup controller for the configured
Debian ChromaPad. Recovery-builder and touchscreen sources are maintained in
[`debian_recovery/`](debian_recovery/README.md). The running controller uses
the separately installed recovery builder at
`/usr/local/lib/chromapad-recovery-builder` and the installed controller/service.
Cloning this repository alone does not install those components. The NAS paths
and device checks are specific to this configured pad.

Run the familiar command on the pad. Windows is not needed:

```sh
sudo /root/Git/ChromaPad-Backup/update_factory_recovery_img.sh
```

Finish printing and turn off heater targets first. The command checks printer
readiness, starts a background service, and opens its live logs. Ctrl+C closes
the viewer; the backup continues. Use `--logs` to reconnect, `--status` for
service status, or `--plan` to check readiness without starting a backup.

The first run creates `/media/raid1/coprint/coprint-debian.img` and selects it
through `coprint.img` only after verification. The existing dated stock image
is preserved. Subsequent runs update the same Debian image in place. There are
no dated Debian images or separate full source backups.

The image contains a sparse filesystem holding the saved Debian system and a
smaller recovery environment. Updates preserve software, printer settings and
user files, excluding transient files, mounted drives and routine logs.
Rsync uses file size and modification time to skip unchanged files, like the
original updater. One copy runs with application writers paused, followed
by a full comparison using the same quick check. Files changed while deliberately preserving both size and timestamps
are not detected by that check. The finished saved filesystem is hashed once;
recovery verifies that hash before writing and checks the restored bytes.
The checksum runs locally on the NAS after the pad fully unmounts the image,
avoiding a full payload read back over the network. The first run also populates the recovery environment;
later runs reuse its unchanged files.
Only previously active printer services are stopped and restarted. Other
application writers pause for the consistent copy and comparison. Printer services
return before offline recovery packaging. Rehome before printing afterward.

The image is incomplete during an update. An interruption can invalidate it;
check the job result before copying it to USB. No previous Debian generation
is retained for rollback. The stock fallback is not modified.

Success requires `BACKUP_COMPLETE_PRINTERS_RESTORED` in the log and:

```sh
sudo systemctl show chromapad-backup.service -p ActiveState -p Result -p ExecMainStatus
```

These must show `ActiveState=inactive`, `Result=success` and `ExecMainStatus=0`.
The compact current
record is `/media/raid1/coprint/coprint-debian.json`; successful state is `READY`.
The latest bounded diagnostic reports are in `coprint/backup-info`.

The image is about 24.50 GiB logically. NAS space checks reserve only its
possible remaining allocation plus 512 MiB, rather than a fixed 45 GiB.
The first image therefore needs about 25 GiB free on the NAS. Local disposable
boot/runtime work requires 1.5 GiB free on the pad. The image also needs room
internally for the saved system, recovery environment, and recovery logs.
Temporary work is cleaned after success or a handled failure; work with a
surviving mount is retained for inspection rather than removed unsafely.

The completion button writes timestamped startup, verification, display/input,
and failure events to `/var/lib/chromapad-recovery/completion-events.jsonl` on
the USB. Each event is flushed and synced, including tracebacks on failure.
The service also appends stdout/stderr to `completion-service.log` in that
directory, capturing interpreter errors before the event logger starts.
These diagnostics do not change the checks required before enabling shutdown.
They are included in newly built images; existing USB media retain their old
code until rewritten. A missing button alone does not establish restore failure;
the matching build's `completed.json` and restore `result.json` record that result.

Write the completed `coprint.img` to USB with an image writer. Booting that USB
automatically restores the matching pad. The touchscreen shows progress and
offers shutdown only after successful verification. Shut down, remove USB,
then cold-boot eMMC. Backup does not flash a USB or perform a physical restore.

The implementation keeps target identity checks, firmware protection, source
comparison, filesystem checks, payload checksums, guarded boot, restoration
readback and cleanup. The recovery engine reads both earlier compressed
payloads and the new raw sparse payload. No backup schedule is installed.

The older generation builder remains available for history/rollback, but the
rolling command does not use `coprint_2_debian` or retain its old build products.

The pad boots a versioned U-Boot payload from the eMMC FAT partition rather
than `/boot/vmlinuz-*` directly. Install
`debian_recovery/chromapad-emmc-kernel-postinst` as
`/etc/kernel/postinst.d/zz-chromapad-emmc-boot`. After the normal DKMS and
initramfs hooks finish, it uses the guarded eMMC publisher to stage, validate,
hash-check and atomically activate the matching kernel payload. It does nothing
when that kernel is already recorded. The publisher retains the previous boot
entry and generation for rollback; successful boots should be confirmed before
removing older inactive generations.

For source development, run `python3 tests/run_unit_tests.py` on Linux with
Python 3, Pillow, rsync and DejaVu Sans installed. This runs the unit suites
using temporary files and mocked device/service operations. It does not start
a backup, restore the pad or power it off. Private-input integration tests are
described in the [builder notes](debian_recovery/README.md).

## Backup phase timing

The supplied service enables phase timing. To turn it off, use
`sudo systemctl edit chromapad-backup.service` and add:

```ini
[Service]
Environment=CHROMAPAD_BACKUP_TIMINGS=0
```

Remove that setting to enable it again. Editing the service does not start a
backup. For a direct foreground invocation, set `CHROMAPAD_BACKUP_TIMINGS=1`
in the worker process's environment. When disabled, phase timing emits no log
lines or new timing report; an older exported report remains historical data.

Enabled runs emit `TIMING_START` and `TIMING_END` lines in the service log,
including elapsed seconds and `OK` or `FAILED`. The latest run also saves
`/media/raid1/coprint/backup-info/phase-timings.json`, even after a handled
failure. Timings use a monotonic clock; UTC start times help correlate logs.
Nested phase durations overlap and must not be summed. `backup_work_total`
covers image checks/initialization, capture and recovery finishing, including
mount cleanup; it excludes readiness, report export and final activation.
Capture details include firmware checks, rsync, the paused copy and comparison,
printer stop/capture/restart, trimming, runtime refresh, filesystem checks and
payload hashing. Finish details separate packaging, validation and smoke tests.
Abrupt power loss may prevent report export; timing lines already written to
the journal may still be available. Reports are replaced by each run.

These changes must be installed into both the controller and recovery builder
before the normal launcher emits timings. Updating this checkout alone does
not deploy them. The builder's tool manifest must accompany its changed files.

The recovery data partition is now 24 GiB. USB media must have at least
24.5 GiB actual capacity (normally sold as 32 GB or larger). Existing legacy
12.5 GiB rolling images require the explicit `enlarge_recovery_image.py`
migration after deploying the matching controller/builder. The migration
checks ownership, old partition geometry and filesystem UUID, grows only
the image file and its outer ext4 filesystem, and leaves the image FAILED
until a complete backup succeeds. It retains migration diagnostics under
`/var/tmp/chromapad-image-expansion-*`. It never writes a physical disk.

Recovery refresh omits documentation, compilers and their libraries, Node
packages, PowerShell, translations and contents of `/var/cache` from the
recovery environment (`RUNTIME_OMITTED` in `rolling_recovery.py`). Existing duplicates
there are removed on the next successful refresh. The saved Debian payload
still includes these paths, so restoration coverage is unchanged. Runtime
copy reports now include rsync statistics and itemized changes. The first
refresh after this change includes cleanup work; later runs are the useful
comparison for steady-state timings. Payload hashing remains unchanged.

Codex diagnostic databases (`/root/.codex/logs_*.sqlite*`, including SQLite
sidecars) and `/root/.codex/models_cache.json` are excluded as transient logs
and cache. Codex state databases, session history, configuration, skills and
plugins remain included. Close Codex for a consistent copy of that state;
background diagnostic/cache updates alone no longer fail the final comparison.

## NAS-side payload verification

Backup requires noninteractive SSH access as the locked `chromapad-backup`
account on `192.168.0.2`, with an already trusted host key. Its authorized key
is restricted to the pad's source address and a forced command. It cannot
request a shell, choose a program, forward connections or allocate a PTY. Sudo
permits only the exact private-mount-namespace invocation of the fixed,
root-owned checksum helper. Root SSH access is not required.

On the NAS, check out this same revision and place the pad's public key in a
one-line file, then install the boundary:

```sh
sudo ./nas/install-checksum-access.sh 192.168.0.7 /path/to/chromapad-key.pub
```

The installer is idempotent and manages only the dedicated account's key, the
three fixed Python files under `/usr/local/libexec/chromapad-backup/`, and
`/etc/sudoers.d/chromapad-backup-checksum`. The forced dispatcher exposes only
the checksum probe/hash and the existing bounded plan/repack maintenance
operations; it cannot select a path or execute supplied code. Review the
effective sshd policy
it prints: hardening that uses `AllowUsers` must permit
`chromapad-backup@192.168.0.7`. The installer does not weaken or reload sshd.
After installation, this read-only probe from the pad must pass:

```sh
printf '%s\n' '{"schema":1,"operation":"probe"}' | \
  ssh -o BatchMode=yes -o StrictHostKeyChecking=yes chromapad-backup@192.168.0.2
```

Preflight checks this fixed helper, the NAS filesystem tools and the absence
of a surviving NAS checksum mount before any image changes or printer stops.
SSH failures stop the job; verification is never skipped or silently weakened.

After capture, runtime refresh and the saved-filesystem check, the pad syncs
and unmounts all image filesystems and detaches its loops. It then sends one
bounded JSON request to the installed helper. The helper rejects unknown
fields, paths outside dpkg metadata, invalid geometry, malformed hashes and
requests beyond the supported image limits. In a private mount namespace,
the NAS checks the image identity, partition geometry and filesystem UUIDs,
mounts the outer recovery filesystem read-only without journal replay,
and hashes every byte of the saved payload with SHA-256. It also mounts the
saved filesystem read-only and compares its package database with SHA-256
pins taken from the paused source. It returns the result only after unmounting
and detaching both loops, inner first. Packaging then resumes on the pad.
The recovery format, pre-restore checksum and restored-byte readback are unchanged.

The NAS requires `python3`, `sudo`, `unshare`, `losetup`, `blkid`, `mount` and
`umount`. Its fixed helper, private mount namespace and local lock isolate
checksum jobs. The pad retains `nas-payload-hash.txt` and
`payload-hash.json` in `backup-info`; `payload_sha256` includes SSH and remote
cleanup time. An SSH timeout or cleanup failure fails the backup; inspect the
NAS loop attachment before retrying if preflight reports it is still busy.
The full helper operation has a 30-minute timeout.

A read-only benchmark on the same verified image took about 3m40s including
SSH, versus 8m57s when hashed on the pad, with identical checksums. A complete
backup duration also depends on the source-content and metadata checks below.

## Single consistent system copy

Routine backup performs one system rsync with application writers paused,
then a full-tree dry-run comparison. The preliminary live copy was removed:
it scanned the whole tree even for tiny updates and printers were already
stopped during it. No source paths or metadata checks were dropped. Boot
checks, source identity checks, final sync, NAS payload hashing and restore
verification are unchanged.

Initial captures and retries after a failed backup use rsync content checksums
for the copy. The comparison that follows checks size and timestamps, which
detects source changes during the copy without reading everything again; it does
not re-read newly written files from the NAS. A persistent
`needs_source_checksum` flag clears only after the entire backup succeeds.
Routine updates after a verified success retain size/mtime quick checks.

To cancel a backup, run `sudo systemctl stop chromapad-backup.service`. The image
is unusable until a later backup succeeds. If the image unmounted and flushed
cleanly with no kernel storage errors, the state is `CANCELLED` and the next run
keeps the quick check. Otherwise it is `FAILED` and needs content checksums. A
content check that was already required stays required after cancelling.

This distinction matters after storage exhaustion: a failed write can leave
an allocated file full of zeros while its size and timestamp still match the
source. Resizing the container and retrying with only size/mtime checks does
not repair that file. A whole-payload checksum verifies the bytes in the
snapshot, not their equality to the live source.

The controller rejects NUL-filled package databases before starting, pins
their contents while application/package writers are paused, and requires
the NAS's independent read-only metadata comparison to pass. Kernel storage
errors since the start of the backup also prevent publication, even if copy
commands returned success. `source-package-metadata.json`, `payload-hash.json`
and `kernel-storage.json` retain the relevant verification results. Source
metadata covers dpkg status/diversions/overrides, package information files,
alternatives, triggers and pending-update records. This targeted check complements content recovery
after failures; it is not a full source-content comparison on routine runs.

If the final source comparison finds differences, the rolling capture makes
one additional copy and repeats the complete comparison while applications
remain paused. This handles
files disappearing between scans, such as Codex SQLite WAL/SHM sidecars after
a connection closes, without excluding database state or accepting differences.
Continuing changes after that single retry still fail the backup. The first
differences are retained in `root-comparison-before-retry.json`; the retry copy
has its own `rsync-retry.txt`. Normal matching captures do not run another copy.

During the 2026-10-28 post-restore investigation, 733 package database files
were found filled with zeros in both the saved filesystem and restored pad.
Historical logs from the earlier capacity failure contained lost-write errors
whose inode numbers matched affected alternatives records. Inspection found
allocated, unwritten extents, consistent with those failed writes.
File size, timestamps and filesystem structural checks did not reveal the loss.
Metadata was repaired from exact-version, repository-SHA-256-verified Debian archives
and matching intact database backups. A subsequent audit checked 92,140
package payload files without mismatches or missing files. The affected NAS
snapshot was marked failed and requires checksum-based recapture; successful
boot and a matching payload checksum alone were insufficient evidence of
source-content integrity.

The follow-up live-system audit compared 11,342 tracked files across 13 Git
repositories against their object data, checked 8,679 Python environment files
against wheel RECORD hashes, and validated Moonraker's SQLite database and
stored record encodings. Twenty configuration/settings/script references from
the last Ubuntu image matched except for the deliberate preheat-disable change.
Existing local application patches were reviewed separately from corruption.

A read-only extent scan found eight additional affected generated files in
APT/linker caches, PackageKit transaction storage and the DKMS build cache.
These were quarantined and regenerated. The working installed Wi-Fi module
was retained unchanged; its source and kernel ABI matched the rebuilt cache.
The final scan checked 142,541 files in the backup scope with no remaining
unwritten file-data extents. This strengthens confidence in the repaired live
source without asserting that every historical application value has an
independent reference. A fresh checksum-based backup is still required before
the held NAS image can be used again.

This avoids one scan (about 84 seconds in the preceding full backup), but
actual savings depend on changed data and cache state. Application writers
now remain paused for the entire copy; a large update or first full capture
may pause them longer than the old two-copy approach. Only previously active
services are restarted, and printers still return before offline packaging.

New nested timings separate `consistent_rsync`, `boot_files_copy`,
`root_comparison`, `boot_validation_and_inputs` and `payload_sync`.
`application_pause_and_resume` includes service stop/start; durations overlap
and must not be summed. `rsync-final.txt` holds the sole copy report, and the
obsolete `rsync-initial.txt` report is removed on export.

## Verified recovery artifact reuse

Rolling backups can reuse the guarded initramfs and RAM tool archive. Input
fingerprints cover file contents, permissions/ownership, symlink targets,
builder code and the complete selected dependency set. RAM packaging resolves
its dependency graph again on every lookup, including new Python/Pillow files
and changes in library search precedence. Initramfs inputs include the raw
initrd, generated guard, target-tool loader resolution, tool/library contents,
initramfs hooks and package state. Re-created input timestamps alone do not
invalidate a content-equivalent artifact.

Artifacts occupy two fixed slots under the root-private disposable directory
`/var/cache/chromapad-recovery-artifacts`, excluded from the saved system. A cache
hit verifies the artifact's SHA-256 and the copy used by the build. Missing,
changed or corrupt entries rebuild normally. New artifacts are published only
after image validation and the launcher smoke test succeed. Cache publication
errors are diagnostic and do not invalidate an otherwise verified backup.
Deleting this cache simply forces rebuilding.

The first successful backup populates the cache; the following unchanged run
can benefit. `/media/raid1/coprint/backup-info/artifact-cache.json` reports
`BUILT` or `HIT` and per-artifact seconds including input checks. New boot
arguments, manifests and restore authorization are still generated each run;
final image validation, toolchain/display checks, launcher smoke, the full
payload checksum and restore readback remain enabled.

RAM input planning hashes each regular file while checking its ELF signature,
then reuses that fingerprint within the same offline-root operation. Symlinks
are still resolved and recorded. `readelf` checks run in batches of at most 64
files, with each output section checked against its requested filename; newly
discovered dependencies are checked in subsequent batches. The report's
`input_check_seconds` separates input planning from artifact retrieval/building.
Builder changes invalidate the cache, so the first backup after an update may
rebuild artifacts before subsequent backups can reuse them.

A read-only experiment verified fresh artifacts against the last successful
image by comparing their contents, permissions, ownership and symlinks. A
second lookup in an isolated cache reused byte-identical artifacts: combined
artifact work fell from 60.7s to 15.1s. This is a component benchmark with warm
filesystem caches, not a measured full-backup saving. A subsequent production
cache hit took 36.4s for the RAM archive: a read-only profile showed input
planning dominated and archive retrieval/verification took only 0.7s. Combining
reads and batching dependency checks reduced a warm-cache prototype from
4.8s to 3.0s with identical fingerprints. Normal backup timings are needed to
measure the saving with colder filesystem caches.

## Recreate a smaller recovery container

`sudo python3 /usr/local/lib/chromapad-backup-promoter/recreate_recovery_image.py`
reports a proposed capacity without changing the image. Add `--run` to recreate
the last verified `READY` snapshot in a freshly formatted container on the NAS.
This preserves the snapshot's date and contents; it does not capture a new
backup. The existing image stays available until the replacement is verified.
After first deploying the capacity-aware backup tools, run a normal backup
before copying the image to a PC or testing a restore. Recreation alone does
not put the updated tools inside the saved system; an older restored controller
would still expect the previous fixed image capacity.

Capacity uses the snapshot's allocated filesystem space, plus 15% or 1 GiB
free (whichever is larger), another 256 MiB for filesystem metadata, rounded
up to 512 MiB. The boot partition and all restore identities remain unchanged.
The NAS copies files with sparse-file support, compares every file's content
and metadata, checks the full raw payload SHA-256 against the verified pin,
and checks the new unmounted filesystem before publication. This recreates
the filesystem rather than shrinking it. A temporary second image requires
additional NAS space during the operation. Only the verified replacement is
retained after successful publication.

The controller accepts the recorded capacity while retaining fixed boot
partition offsets and strict ownership/identity checks. Later backups never
shrink it: if available space cannot cover a free-space floor and twice the
increase in source filesystem usage since the previous capture, the container
is enlarged in 512 MiB steps. This budgets growth in both the saved system
and recovery runtime. It is conservative because transient source files may
also contribute to filesystem usage. An unusually large change during a run
can still exhaust capacity and fail safely; recreation does not remove the
separate recovery environment.

An interrupted recreation leaves the current image intact before publication.
A publication journal and previous-image link protect the replacement step;
if those remain after interruption, inspect them before retrying. Do not use
a partially built `.coprint-debian.rebuild.img`. Physical USB boot/restore
validation remains a separate check after changes to the container layout.

`sudo python3 test_recreate_filesystems.py` exercises recreation, complete
content comparison, checksum verification and subsequent growth on disposable
file-backed filesystems. It requires the installed private boot prefix and
never accesses the device's eMMC as a restore target.
