# OpenClaw prompt NUL handling

OpenClaw launches `openclaw agent --local` with the user prompt in the
`--message` argument. An embedded NUL byte cannot cross the POSIX process
argument boundary: Python rejects the argv vector with `ValueError: embedded
null byte` before the CLI starts. Dataset problem statements and per-case
prompt files are external text, so the OpenClaw prompt builder must keep the
argument launchable without dropping the surrounding text.

## Free-form text

The prompt builder renders each NUL in free-form text as the four printable
characters `\x00`:

- `instance.problem_statement`
- per-case custom prompt guidance loaded from `prompts_dir`
- optional skill text appended to `AGENTS.md`

Other whitespace (newlines, tabs, carriage returns) and Unicode characters are
preserved verbatim. A prompt with no NUL bytes is byte-for-byte unchanged.

## Structured fields

Repository names, instance IDs, and base commits are structured identifiers.
A NUL in any of these fields raises `ValueError` naming the field before the
prompt is assembled or any prompt resource is loaded. Instance IDs continue to
be validated by `validate_instance_id`, which rejects all control characters.

## Client boundary

`OpenClawClient.run_prompt` validates the final prompt before building the CLI
command:

- non-string prompts raise `ValueError` with the received type
- prompts containing NUL raise `ValueError` before `run_command` is called

Prompt validation runs before session ID and timeout validation, so a bad
prompt never reaches the subprocess layer. Empty strings, newlines, and tabs
remain valid prompt text.

## Examples

| Input | Result |
|---|---|
| `problem_statement = "one\x00two"` | prompt contains `one\x00two` as literal text; no NUL byte |
| `repo = "org\x00/repo"` | `ValueError` naming `repository` |
| custom prompt file with NUL | guidance contains `\x00` escape; prompt has no NUL |
| `skill_text = "line\x00two"` | `AGENTS.md` text contains `line\x00two` literal |
| `run_prompt("bad\x00prompt", ...)` | `ValueError`; `run_command` is not called |

## Verification coverage

The contract is exercised by two unit test modules:

- `tests/unit/agents/test_openclaw_prompt_nul.py` covers NUL escaping in problem
  statements, literal `\x00` text, BOM-prefixed custom prompts, NUL-only
  prompts, and structured-field rejection.
- `tests/unit/agents/test_openclaw_client_prompt_validation.py` covers client
  rejection before subprocess launch, non-string prompts, Unicode and
  whitespace preservation, and built prompts with NUL problem text or custom
  guidance.

Existing prompt and adapter tests remain green because prompts without NUL
bytes follow the original template and argument layout.
