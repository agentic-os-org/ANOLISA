# Embedded NULs in the cosh prompt

SWE Runner passes the entire Docker prompt to `cosh` as one positional
argument. A problem about binary records can contain an actual NUL
(U+0000). Operating systems use that character to terminate arguments,
so even one embedded NUL prevents the process from starting.

## Rendering rules

[`build_prompt()`](../src/swe_runner/run/prompting/prompts.py) treats each
input according to its role in the prompt.

| Input | Handling of a NUL |
| --- | --- |
| `problem_statement` | Render each occurrence as the four printable characters `\x00`. |
| Per-case guidance | Apply the same replacement after loading the optional file. |
| `repo`, `base_commit` | Raise `ValueError` naming the field to avoid changing checkout identity. |
| `instance_id`, `container_name`, `work_dir` | Existing name and path checks reject NULs. |

Each converted field emits one `PROMPT_NUL_ESCAPED` warning with its field
name. The warning omits the text. The renderer leaves existing backslashes,
quotes, Unicode and line breaks intact. The shared file loader still handles
a UTF-8 BOM, universal newlines and outer whitespace before rendering.

## Checking provenance

An actual NUL and an existing literal `\x00` look identical after rendering.
Use the dataset row and per-case file hashes to compare the original inputs.
The prompt hash covers the text sent to cosh. OpenClaw builds its own prompt.

See the [executable example](prompt-builder-examples.md) for a local check.
