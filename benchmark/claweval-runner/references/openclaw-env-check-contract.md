# OpenClaw filesystem cleanup contract

## A workspace needed by a profile

Consider this layout under the directory containing the selected config.
Each arrow represents a symbolic link with the target shown on the right.

```text
openclaw.json -> current/default.json
current -> workspace-claweval-live/active
workspace-claweval-live/active -> ../profiles
workspace-claweval-live/notes.txt
profiles/default.json
workspace-claweval-old/
```

Resolving `openclaw.json` gives `profiles/default.json`. Opening it through
the selected name still requires `workspace-claweval-live/active`. The check
reports only the old workspace when there are no other issues. Running
`--fix` removes that workspace and preserves the live one, including its notes.

## What the sweep keeps

- Inspect the selected path and its resolved target, including the `.bak`
  and `.last-good` names beside each. Follow links in parent directories
  as well as links at the filename. A relative link starts in its own directory.
- Keep each entry used along the way. An unused link to the same destination
  can still be removed if it matches a cleanup pattern.
- Apply the same rule to `workspace-claweval-*`, `agents/claweval-*` and
  `mcporter/claw-eval-*.json`. Config rewrites can still refresh backup content.

## Inspection failures

If a link cannot be read, the script reports `cannot inspect config paths`
and skips filesystem removal for that pass. Other cleanup steps can still run.
Check the link and its permissions before retrying. A persistent inspection
error yields status 1 in check mode and 2 after the final `--fix` check.
An invalid config argument can still fail earlier with status 2.
