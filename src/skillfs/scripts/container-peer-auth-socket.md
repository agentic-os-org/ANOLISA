# Container peer-auth probe notify socket path contract

`container-peer-auth-probe.py notify-server` binds a one-shot Unix socket at
the `--socket` path. The probe treats that path as caller-owned test state and
must not mutate unrelated files or directories.

## Parent directory rules

- A newly created socket parent directory is created with mode `0700`; only
  the directory created by the probe is chmodded to `0700`.
- An existing parent directory is left with its current permissions. Passing
  `--socket /tmp/notify.sock` no longer changes `/tmp` to `0700`.
- A filesystem root (`/`) as the parent, a symlink parent, or a non-directory
  parent is rejected with a probe error instead of being modified.

## Existing socket path rules

- If the socket path does not exist, the probe binds it normally.
- If it already exists as a Unix socket, the stale socket is removed before
  binding.
- If it exists as a regular file, directory, or symlink, the probe fails
  without unlinking it.
- If `bind` fails, the probe only removes the socket path when this process
  successfully bound it; a path that appeared during the bind race is left
  untouched.

These rules keep the notify probe safe to run with a temporary or shared
`--socket` path while still replacing a stale socket from an interrupted run.
