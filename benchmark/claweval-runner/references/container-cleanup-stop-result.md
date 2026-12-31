# Container cleanup stop results

`runner.stop_container(handle)` reports whether Docker stopped the container:
a truthy result means success, while an explicit `False` means the stop
failed. Older test doubles may return `None`; callers keep their legacy
success behavior for that value and only surface an explicit `False`.

Cleanup paths that stop ClawEval sandbox containers log a warning on `False`
instead of reporting the container as stopped or ignoring the result:

- `scripts/prompt_task.py` logs `[warn] stop_container: failed to stop container`
  and does not print `Container: stopped`.
- `sandbox.py` teardown logs `[sandbox] WARN: stop_container failed during
  teardown` while continuing the remaining teardown steps.
- `ToolInjector.cleanup_parallel()` logs `[cleanup] stop_container failed for
  <task_id>` while continuing to clean the remaining slots and config.

Cleanup still catches exceptions from `stop_container()` and keeps the rest of
the cleanup sequence running; warnings do not mask the primary task failure.
