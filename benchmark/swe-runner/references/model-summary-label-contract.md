# Model summary label contract

SWE trace analysis writes one model label per trace execution. The label is used
in the detail CSV, the per-case summary, and the grouped `trace_model_summary.csv`.
A literal semicolon inside a model name must never look like the separator that
joins multiple models in one session.

## Recorded model resolution

1. Use `models` when it is a non-blank string.
2. Use `models` when it is a list containing at least one non-blank string; keep
   first-seen order and drop repeated names.
3. Otherwise use `model` when it is a non-blank string.
4. Otherwise collect non-blank `steps[].model` names in first-seen order, dropping
   repeated names.
5. If none are present, use the empty label for the unknown group.

Non-string and blank values are ignored at every level.

## Label encoding

Each recorded model name is escaped before joining:

- a backslash becomes two backslashes;
- a semicolon becomes a backslash followed by a semicolon;
- every other character is unchanged.

Escaped names are joined with an unescaped semicolon. Plain names without
backslashes or semicolons keep their existing labels, such as `model-a` or
`model-a;model-b`. A single model named `A;B` becomes `A\;B`, while the
two-model combination `A` and `B` remains `A;B`.

The encoding is unambiguous: scanning left to right, `\\` is a literal
backslash, `\;` is a literal semicolon, and an unescaped `;` separates model
components. One-element `models` lists and step-level model names use the same
encoding as `model` and `models` strings.

## Grouping

`trace_model_summary.csv` groups rows by the encoded label. Two executions share
a group only when their encoded labels match, so a literal semicolon name cannot
merge with a model combination. Case counts, execution counts, token totals,
means, trimmed means, and step means are computed per encoded group as before.
The detail and per-case CSV model columns show the same encoded label.
