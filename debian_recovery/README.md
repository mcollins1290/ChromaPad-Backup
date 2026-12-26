# Recovery builder source

| File | Purpose |
| --- | --- |
| `rolling_recovery.py` | Pad side of a backup: copy, comparison, NAS requests and packaging. |
| `nas_request.py`, `nas_image.py` | NAS side: request dispatch, then open, receive, seal, check and release the image. |
| `nas_payload_hash.py` | Image identity checks, checksum and package database comparison. |
| `nas_repack_image.py` | Rebuild the image in a smaller container. |
| `chromapad_debian_backup.py` | Shared pad helpers: identity, pausing services, copy exclusions, boot validation. |
| `recovery_build_common.py` | Image geometry, mounts and installed-file verification. |
| `build-recovery-config.py` | Boot files, service configuration and recovery manifest. |
| `recovery_artifacts.py`, `recovery_initramfs.py`, `package_recovery_runtime.py` | Build or reuse the guarded initramfs and restore toolchain. |
| `audit-`, `validate-`, `smoke-*.py` | Checks on the finished image. |
| `chromapad_recovery.py`, `recovery_ram_launcher.py` | Restore engine, run from RAM on the recovery USB. |
| `recovery_ui.py`, `recovery_shutdown.py` | Touchscreen progress and shutdown button. |

## Private build inputs

Three files are not in Git: `emmc-readiness-evidence.json`,
`protected-reference.json` and `assets/usb-prefix.bin`. `private-inputs.json` pins
their hashes. `deploy.py` copies them from the installed builder and refuses any
other contents. It also generates `tool-manifest.json`, which every run verifies.

A fresh clone is therefore enough for review and unit tests, but not to provision
another pad.

`test-probe-guard.py` needs the private readiness evidence. It uses mocked tools
and regular files.
