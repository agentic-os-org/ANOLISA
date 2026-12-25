# Completion Output Store

`complete_instance_run()` finalizes one prepared run and persists its result.

- When `output_store` is omitted, `output_dir` is validated with
  `resolve_directory_path()` before finalization and used to build a
  `RunOutputStore`.
- When `output_store` is provided, it is used as-is and the unused `output_dir`
  is not validated; `RunOutputStore` validated its own directory at construction.
- `InstanceRunLifecycle` still validates `output_dir` because it uses that path
  for input manifests and logging even when a store is injected.
