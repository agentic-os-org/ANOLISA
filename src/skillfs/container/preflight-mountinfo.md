# SkillFS Preflight Mountinfo Matching

`preflight.sh` matches `/proc/self/mountinfo` field 5 against
`SKILLFS_MOUNTPOINT`. Linux escapes spaces, tabs, newlines, and backslashes in
field 5 as `\040`, `\011`, `\012`, and `\134`. `mountinfo_query` encodes the
configured mountpoint the same way and reads it from `ENVIRON`, because
`awk -v` decodes backslash escapes in its assignment. `mountinfo_lines_for` and
`mount_fstype_for` share this matcher, so residual FUSE mount detection and the
non-FUSE refusal check work for paths containing those characters.

Regression tests in `tests/test_preflight_mountinfo.py` cover escaped spaces,
tabs, newlines, literal backslashes, non-FUSE refusal, and the no-residual path.
