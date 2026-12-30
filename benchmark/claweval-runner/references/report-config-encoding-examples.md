# Report configuration encoding examples

Configuration files are read as UTF-8 text. Valid UTF-8, including non-ASCII
keys, values, and emoji, loads normally. Bytes that are not valid UTF-8 fail
with a value error that names the configuration file and states that the file
is invalid UTF-8.

## Invalid UTF-8

Examples that are rejected with a filename and invalid UTF-8 message:

- a file containing a lone `0xff` byte in a value;
- a file containing `0xfe` bytes before a key;
- a truncated multibyte sequence at the end of a value.

The error does not expose decoded secret values. It identifies the file path
and the encoding problem so the caller can fix or replace the configuration.

## Preserved file errors

A missing configuration path still raises `FileNotFoundError`. Empty files,
`null` documents, and empty mappings still produce fallback trace, task, and
output directories. Non-mapping roots and invalid YAML still fail with a
value error naming the file.

## Duplicate merge-key example

```yaml
defaults:
  <<: {trace_dir: first}
  <<: {trace_dir: second}
```

The second merge key is rejected instead of silently selecting one of the two
directories. A configuration with one merge key continues to resolve its
directory and judge settings normally.
