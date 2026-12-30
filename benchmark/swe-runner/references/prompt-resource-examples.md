# Check a prompt resource locally

From `benchmark/swe-runner` with the runner dependencies installed, run
this example to compare the [optional and required loaders](prompt-resource-contract.md).
It uses a temporary directory and removes the sample file on exit.

```bash
PYTHONPATH=src python3 -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from swe_runner.run.prompting import prompt_resources as pr

with TemporaryDirectory() as directory:
    prompt = Path(directory) / "demo__repo-7"
    prompt.write_bytes(b"Review\x00tests")
    assert pr.load_custom_prompt(prompt.name, prompts_dir=directory) == "Review\x00tests"
    assert pr.load_required_custom_prompt(prompt.name, prompts_dir=directory) == "Review\x00tests"
    prompt.write_bytes(b"\xff")
    assert pr.load_custom_prompt(prompt.name, prompts_dir=directory) is None
    try:
        pr.load_required_custom_prompt(prompt.name, prompts_dir=directory)
    except RuntimeError as exc:
        assert isinstance(exc.__cause__, UnicodeDecodeError)
    else:
        raise AssertionError("Expected a decode failure")
    prompt.write_text("Review tests\n", encoding="utf-8-sig")
    assert pr.load_required_custom_prompt(prompt.name, prompts_dir=directory) == "Review tests"
PY
```

Expect a `CUSTOM_PROMPT_LOAD_FAILED` warning for the invalid UTF-8 file and a
successful exit after the valid prompt loads. For a skill, look for
`BUILTIN_SKILL_UNAVAILABLE` in the optional loader's log. Prompt builders
escape NULs in free text before the text crosses a process argument boundary.
