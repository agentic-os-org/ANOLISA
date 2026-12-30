# Prompt and skill text in SWE Runner

The [resource loaders](../src/swe_runner/run/prompting/prompt_resources.py)
decide whether an agent can use a guidance file. Path validation alone
does not read its contents. See [resource directories](../README.md#prompt-resource-directories)
for the directory layout and mutually exclusive guidance modes.

## Text accepted by the loaders

- Use UTF-8 with an optional leading byte order mark (BOM).
- Newlines use Python text mode. The loaders trim surrounding whitespace
  and preserve internal line breaks and tabs.
- NUL (U+0000) is valid UTF-8 and is returned unchanged. Prompt builders
  escape NUL in free text before the text crosses a process argument
  boundary, so the loaders keep the original text for other consumers.
- Literal backslash sequences such as `\x00` remain ordinary text.

## Outcomes after path validation

The optional loaders are `load_custom_prompt` and `load_optional_builtin_skill_text`.
Use `load_required_custom_prompt` or `load_builtin_skill_text` when a missing
or unreadable file should stop the caller.

| Input | Optional loader | Required loader | `builtin_skill_available` |
| --- | --- | --- | --- |
| Nonempty readable text, including NUL | Trimmed text | Trimmed text | `True` |
| Missing file | `None` | `FileNotFoundError` | `False` |
| Empty after decoding and trimming | `None` | `RuntimeError` | `False` |
| Read error or invalid UTF-8 | `None` | `RuntimeError` with the original cause | `False` |

Invalid paths still raise `ValueError` during resolution. The loaders leave
the files untouched. See [examples](prompt-resource-examples.md) for a local check.
