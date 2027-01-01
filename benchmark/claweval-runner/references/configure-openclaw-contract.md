# OpenClaw configuration writes during ClawEval setup

Use this reference when an editor, a profile manager or another setup
process can update the same configuration as `scripts/configure_openclaw.py`.
The check applies to `--config`, `OPENCLAW_CONFIG` and the default file.

## What the script checks

The script records the resolved destination and the bytes it parses. It
stages the complete JSON beside that destination. Before replacing the
file it checks the selected path, file identity, mode, size, modification
time and original bytes. A profile switch can change the destination even
when two names refer to the same inode. A formatting-only edit also counts.

Direct calls to `write_config_atomically(config, path)` have no earlier
read to compare. They check the destination and metadata from the start
of the write and refuse to overwrite a file that appeared during staging.

## Handling a conflict

On a detected change, the CLI exits with status 1, reports the conflict on
stderr and discards its staged file. Check which profile is active, review
the latest file and [retry setup](configure-openclaw-examples.md).
Serialize writers when every update must be preserved. Another save can
still occur between the final check and the atomic replacement.
