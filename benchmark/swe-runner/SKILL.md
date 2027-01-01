# SWE-bench Runner Metadata Collectors

Metadata collectors run once per result and receive a read-only copy of the
agent metadata mapping. Register a collector through `AgentDescriptor` or the
legacy `register_metadata_collector()` API; registering the same collector
through both paths runs it once.

Collectors must return `CollectedMetadata`. A collector that mutates its input
or returns another type raises `TypeError` before result summaries or run
metadata are written.

`run_metadata.json` keeps all 13 `RUN_METADATA_CORE_KEYS` (`started_at_ns`,
`ended_at_ns`, `started_at`, `ended_at`, `agent_name`, `agent_names`,
`workers`, `instance_ids`, `instance_count`, `attempt_count`, `succeeded`,
`failed`, `run_count`) authoritative: collector `run_metadata_mappings`
entries using a reserved core key are ignored with a
`RUN_METADATA_RESERVED_KEY_IGNORED` warning, and blank or non-string mapping
entries are omitted.

# SWE-bench Runner Batch Progress

Batch progress renders each instance ID literally: Rich markup and emoji
shortcodes are not interpreted, and backslashes and control characters are
escaped as `\\`, `\xNN`, `\uNNNN`, or `\UXXXXXXXX` in the progress line and
`BATCH_PROGRESS` log entries. Other per-instance log lines (such as
`BATCH_WORKER_PICK` and `BATCH_SUBMIT`) still log the raw ID.

# SWE-bench Runner Cosh Launch Errors

`CoshAdapter.run()` classifies launch failures from `run_command()`:

- A missing or non-directory working directory raises `FileNotFoundError`
  with the working directory path, including `NotADirectoryError` from
  `subprocess` for `ENOTDIR` or `ERROR_DIRECTORY`.
- A missing or unusable `cosh` executable raises `AgentNotFoundError`.
- Diagnosis uses `os.path.isfile()` / `os.path.isdir()` and treats probe
  errors as absent, so `PermissionError` cannot replace the launch failure.

# SWE-bench Runner Result Metadata at Report Time

When extending `swe-runner run`, return nonblank string keys and values in
both `CollectedMetadata` mappings. The runner skips invalid entries before
merging each contribution. A blank override therefore leaves an earlier
session ID intact. Valid values retain their original whitespace.

See the [agent lifecycle contract](references/agent-lifecycle-contract.md)
for merge order, retry behavior and examples of the two output formats.

# SWE-bench Runner Log Destinations

`setup_logging()` resolves the log path, rejects symbolic links and
non-regular destinations, and only then creates the output directory and
opens the handler. A FIFO or socket path raises `ValueError` instead of
blocking or replacing the destination, and a symlink target is never
truncated.

Handler replacement installs the new `_RunFileHandler` before removing root
handlers and closes only runner-owned handlers; a failed setup keeps the
previous handlers intact. Use `log_filename(suffix)` for preflight paths.

See the [log destination contract](references/logging-destinations.md) for
the full matrix of accepted and rejected destinations.

# SWE-bench Runner Manifest File Boundaries

Input-manifest file records describe regular directory entries only. A direct
symbolic link, a broken link, a directory, or an entry that cannot be `lstat`
is represented as `exists: false` and has no content digest. The recorder does
not follow a link to another file or directory, so profile provenance cannot
silently include content outside the requested path.

The streaming digest checks the opened descriptor and compares its device and
inode with the original directory entry. If the entry is replaced while it is
being read, the operation fails instead of publishing a digest for a different
object. Regular files continue to use bounded reads and retain the `path`,
`exists`, `sha256`, and `bytes` fields.

JSON redaction applies the same boundary. A linked configuration produces a
null redacted section while a regular local configuration is parsed and
redacted as usual. The raw file record and the redacted value therefore agree
about which object was eligible for provenance.

# SWE-bench Runner Artifact Write Boundaries

OpenClaw evidence writers (`write_evidence_json()`) refuse to publish evidence
through a linked destination: when the output directory or the evidence
subdirectory is a symbolic link or a Windows NTFS directory junction they log
a warning and return `None` instead of writing into the link target. Regular
directories keep their current behavior.

# SWE-bench Runner RTK Evidence Counting

`rtk_command_count` counts every shell simple-command segment that invokes
`rtk` or `tokenless rtk`, including segments behind reserved words
(`if`/`then`/`elif`/`else`/`while`/`until`/`do`/`!`/`{`), `time` options
(`-p`, `--`), `env` wrappers and assignments, `case` pattern arms, and
`name()` or `function name { ...; }` function bodies. Quoted text, heredoc
bodies with quoted delimiters, arrays, and arithmetic expressions are not
counted.

# SWE-bench Runner Home Expansion

Leading `~` paths in run settings, dataset resolution, CLI path options, and
OpenClaw paths expand only when the selected home directory is non-blank, free
of control characters, and an absolute path. A relative `HOME`, `USERPROFILE`,
or `HOMEDRIVE`/`HOMEPATH` value is treated as an unavailable home and raises
`ValueError` ("home directory is unavailable") instead of resolving the path
against the working directory. `./~/...` stays anchored to the working
directory.

# SWE-bench Runner Local Dataset and Prediction JSON

`iter_dataset_json()` streams local JSON arrays and JSONL files, and
`iter_json_entries()` streams prediction JSON. Both ignore empty chunks,
stop at a definite syntax error without reading the rest of the file, and
decode only to the current member boundary. JSONL errors report original
line and character coordinates, non-object JSONL rows report the source
row number, and top-level prediction scalars such as `null`, `false`, `0`
or `""` are rejected instead of becoming an empty map. A valid number whose
integer prefix exceeds the decoder limit still parses when its fraction or
exponent continues in the next chunk. Repeated keys are still rejected
before a row or prediction is used.

See the [run I/O contract](references/run-io-contract.md) for the
`local-dataset.sha256` byte digest rules.
