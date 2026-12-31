# Check how a binary example reaches cosh

From `benchmark/swe-runner`, run this check with Python 3.12 and the
[runner dependencies](../README.md). It builds the prompt in memory
without starting Docker or cosh.

```bash
PYTHONPATH=src python3 -B - <<'PY'
from pathlib import Path

from swe_runner.common.models import SWEInstance
from swe_runner.run.prompting.prompts import build_prompt

case = SWEInstance(
    instance_id="example__reader-7", repo="example/reader",
    base_commit="abc123", version="1", patch="", test_patch="",
    problem_statement="Split a\x00b into two records.",
)
prompt = build_prompt(case, Path("/work"), "reader")
assert "a\x00b" in case.problem_statement
assert "\x00" not in prompt
assert r"Split a\x00b into two records." in prompt
PY
```

Expect `PROMPT_NUL_ESCAPED field=problem_statement` and a zero exit code.
Using the raw string `r"Split a\x00b into two records."` as input produces
the same displayed text without the warning. The first assertion in the
example specifically checks that the original input contains a NUL.

If the error names `repo` or `base_commit`, correct that field in the
dataset row before retrying. See the [field rules](prompt-builder-contract.md).
