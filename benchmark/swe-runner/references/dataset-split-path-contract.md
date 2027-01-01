# Local dataset split path contract

The local dataset lookup resolves an explicit split before Hugging Face
Datasets discovery runs. That lookup must not turn a split name or a saved
manifest entry into an arbitrary filesystem path.

## Split names

A split name is a single, non-empty path component. The lookup rejects:

- empty names, whitespace-padded names, and names consisting only of spaces;
- the special components `.` and `..`;
- names containing `/` or `\\`;
- Windows drive or root syntax such as `C:test` or `C:/`;
- Unicode `Cc` control characters, including NUL, newline, and carriage return.

When a split name is invalid, `local_split_path` returns `None` and the CLI
keeps the original local dataset path instead of selecting a `.parquet` file
or a saved split directory. Valid names keep both existing lookup forms:

1. `<dataset>/<split>.parquet` when that file exists;
2. `<dataset>/<split>` when that directory contains `dataset_info.json`.

## Saved split manifests

For a saved split directory, `state.json` must be a JSON object whose
`_data_files` field is a list. Each entry must be an object with a string
`filename`. The filename is a relative POSIX path with no empty, `.`, or
`..` components and no duplicate separators. Absolute paths, Windows drive
paths, backslash paths, NUL bytes, and control characters are rejected.

The resolved shard path must also stay inside the saved split directory after
symlinks are followed. A shard symlink that points outside the split is
rejected before the path is returned to the dataset loader. Symlinks that stay
inside the split remain valid.

## Error reporting

Every invalid split manifest is reported as a `ValueError` whose message
identifies the `state.json` path. Malformed JSON, missing files, non-list
`_data_files` values, malformed entries, and escaping filenames all fail
before rows are read or output files are opened.
