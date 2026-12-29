# OpenClaw sandbox identity in SWE Runner

Use the agent id recorded for an attempt when locating its sandbox or
session. The profile directory name alone cannot identify a Docker scope.

## How the runner chooses a name

The [agent id builder](../src/swe_runner/agents/openclaw/identifiers.py)
keeps a lowercase ASCII name of up to 63 characters when mapping and
trimming leave it unchanged. Interior hyphens and underscores are valid.

One compatibility rule also permits a bare name. The entire input must
match `[a-z0-9]+/[a-z0-9]+#[0-9]+` and fit in 63 characters. The slash and
number sign become hyphens. A hyphen within either name would hide the
boundary between them, so `a-b/c#1` and `a/b-c#1` each get a digest.

For other inputs, the runner keeps at most 54 characters from the mapped
name, trims trailing separators, and appends a hyphen and the first eight
hex digits of SHA-256 over the full original UTF-8 input. A character
beyond the visible prefix still contributes to the digest.

| Instance id | Agent id |
| --- | --- |
| `org-repo__1` | `org-repo__1` |
| `org/repo__1` | `org-repo__1-bef11d21` |
| `org:repo__1` | `org-repo__1-2a7d650f` |
| `org.repo__1` | `org-repo__1-b123eece` |
| `django/django#13448` | `django-django-13448` |

## Inspect an attempt

1. Read `agent_id` and `session_id` from the result metadata. Use the
   recorded `openclaw_profile_dir` to locate the per-case profile.
2. Match the agent to its entry in `openclaw.json` and look under
   `agents/<agent_id>/sessions/` for the recorded session.
3. Compare the Docker label `openclaw.sessionKey` with `agent:<agent_id>:main`.
   Cleanup selects containers by this label across profiles.

Earlier attempts may use the unsuffixed name. The runner leaves profile
selection and session naming unchanged. Avoid scheduling a shorthand and
its literal equivalent together, such as `a/b#1` and `a-b-1`. A literal
id can also equal a generated name, and the eight-digit digest can collide.
Separate profiles alone cannot prevent cleanup from matching a shared label.

See [OpenClaw agent ids](../OPENCLAW_AGENT_IDS.md) for the naming rules
and the regression test entry point.
