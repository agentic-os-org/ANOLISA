# SkillFS mount probe file path contract

`skillfs-mount-probe` accepts the probe path through `SKILLFS_PROBE_FILE` or
`--file`. The path must identify a non-empty file inside the configured
mountpoint so the probe verifies the FUSE view the Agent container reads.

## Path rules

- A leading `/` is stripped for compatibility, so `/skills/demo/SKILL.md` and
  `skills/demo/SKILL.md` address the same file under the mountpoint.
- Path components are checked after that normalization. Any `..` component is
  rejected with exit code 1 before the mount table or probe file is read.
- Empty paths, including `/`, are rejected with exit code 1.
- Valid paths are resolved under the mountpoint. A trailing slash on the
  mountpoint is normalized before the mountinfo lookup and path construction,
  so it neither misses the mount entry nor produces a doubled separator. A
  root mountpoint `/` resolves to `/<relative>`.

## Examples

```text
SKILLFS_MOUNTPOINT=/var/lib/skillfs/shared/mount
SKILLFS_PROBE_FILE=skills/skillfs-container-example/SKILL.md  # accepted
SKILLFS_PROBE_FILE=/skills/skillfs-container-example/SKILL.md # accepted
SKILLFS_PROBE_FILE=../secret.txt                              # exit 1
SKILLFS_PROBE_FILE=skills/../../secret.txt                    # exit 1
```

Rejecting parent components keeps the health check bound to the FUSE view:
without this validation, `MOUNTPOINT/../secret.txt` could read a host file and
report a healthy mount even when the FUSE session is not serving the view.
