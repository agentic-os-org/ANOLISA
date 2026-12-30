# OpenClaw agent ids

`build_openclaw_agent_id(instance_id)` in
`src/swe_runner/agents/openclaw/identifiers.py` derives the OpenClaw sandbox
agent name used for one SWE-bench instance. The id is not just a label:

- it names the agent entry that `OpenClawSandboxManager.configure()` writes
  into the per-instance `openclaw.json`;
- it feeds the `openclaw.sessionKey` Docker label (`agent:<id>:main`), which
  `remove_stale_agent_containers()` filters on to delete containers from an
  earlier attempt;
- it is the `agents/<id>/sessions/` directory openclaw writes sessions into,
  which the trace collector reads back.

## Rules

- An instance id that is lowercase ASCII, uses only `[a-z0-9_-]`, does not
  start or end with `-`/`_`, and fits in 63 characters is used unchanged
  (`django__django-13448`).
- A lowercase ASCII id that contains other characters is sanitized to
  `[a-z0-9_-]` and stripped of leading/trailing `-` and `_`, so
  `django/django#13448` becomes `django-django-13448`. Non-ASCII letters become
  `-` as well.
- An id longer than 63 characters (raw or sanitized), one containing uppercase
  or non-ASCII characters, or one whose leading/trailing `-`/`_` were stripped
  keeps a readable ASCII prefix and gets an 8-hex SHA-256 digest of the original
  instance id appended as `-<digest>`, so `_foo_` does not collapse to `foo`. OpenClaw lowercases and truncates agent ids, so without the
  digest two distinct instances would share one agent id, one sandbox scope key,
  and one session directory.
- A sanitized result that would be empty uses `agent` as the readable prefix,
  so a punctuation-only id such as `###` yields `agent-<digest>`.

`safe_session_component()` uses the same digest approach for profile and
session path components, with a 200-byte budget.

## Testing

```bash
cd benchmark/swe-runner
PYTHONPATH=src python -m pytest tests/unit/agents/test_openclaw_agent_id_collisions.py -q
```

## When punctuation changes an agent id

For short lowercase ids, replacing an internal character with `-` also
requires a digest. For example, `org/repo__1` becomes `org-repo__1-bef11d21`,
while `org-repo__1` keeps its name. This separates their Docker cleanup
filters even when the profiles start with the same directory name.

The simple `owner/repo#number` shorthand above keeps its historical spelling.
See the [identifier contract](references/openclaw-identifier-contract.md)
for the exact exception, remaining aliases and how to inspect a run.
