# Local dataset split path examples

These examples show the accepted lookup shapes and the rejected manifest
shapes. Paths are relative to the dataset root.

## Accepted split lookups

Given a dataset root containing `test.parquet`:

- split `test` selects `<root>/test.parquet`;
- split `dev` does not select that file and leaves the dataset root unchanged.

Given a dataset root containing `test/dataset_info.json`:

- split `test` selects `<root>/test`;
- split `test` with `test/state.json` returns the state file, the dataset info
  file, and each shard listed by `_data_files`.

Valid shard entries:

```json
{
  "_data_files": [
    {"filename": "data-00000.arrow"},
    {"filename": "nested/data-00001.arrow"}
  ]
}
```

## Rejected split names

These split values are treated as invalid and never select a file:

- `""` or `"   "`;
- `"."` or `".."`;
- `"../test"` or `"a/b"`;
- `"a\\b"` or `"..\\test"`;
- `"C:test"` or `"C:/test"`;
- any name containing NUL, newline, carriage return, or another control
  character.

## Rejected manifest filenames

Each filename below fails validation with a message naming `state.json`:

- `"../outside.arrow"` or `"sub/../../escape.arrow"`;
- `"/etc/passwd"` or `"C:/escape.arrow"`;
- `"..\\escape.arrow"` or `"\\\\server\\share.arrow"`;
- `"./shard.arrow"`, `"sub//shard.arrow"`, or `"sub/"`;
- `""`, `"."`, or `".."`;
- `"bad\\n.arrow"` or any filename containing a control character;
- a symlink such as `"leak.arrow"` whose target is outside the saved split.

A symlink from `alias.arrow` to `data.arrow` inside the same saved split is
accepted because its resolved target remains inside the split directory.
