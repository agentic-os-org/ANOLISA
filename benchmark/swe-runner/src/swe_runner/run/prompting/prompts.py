# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Agent prompt construction."""

from __future__ import annotations

import logging
import re
import shlex
import unicodedata
from pathlib import Path, PurePosixPath

from swe_runner.common.models import SWEInstance
from swe_runner.run.prompting.prompt_resources import (
    builtin_skill_available,
    load_custom_prompt,
    validate_prompt_resources,
)

logger = logging.getLogger(__name__)


_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _validate_prompt_inputs(
    instance: SWEInstance,
    work_dir: Path,
    container_name: str,
    *,
    use_skill: bool,
    use_per_case_prompt: bool,
) -> None:
    if use_skill and use_per_case_prompt:
        raise ValueError("use_skill and use_per_case_prompt cannot both be enabled")
    if not isinstance(container_name, str) or not _CONTAINER_NAME_RE.fullmatch(container_name):
        raise ValueError(f"Invalid Docker container_name: {container_name!r}")
    if not isinstance(work_dir, Path):
        raise ValueError(f"work_dir must be a Path, got {type(work_dir).__name__}")
    raw_work_dir = str(work_dir)
    if (
        not raw_work_dir
        or not raw_work_dir.strip()
        or raw_work_dir != raw_work_dir.strip()
        or any(unicodedata.category(ch) == "Cc" or ch in ("`", "'", '"') for ch in raw_work_dir)
        or not (work_dir.is_absolute() or PurePosixPath(work_dir.as_posix()).is_absolute())
    ):
        raise ValueError(f"work_dir must be a clean absolute path: {work_dir!r}")

    # Rewriting a repository or revision could point to a different checkout.
    # The resource validator already rejects control characters in instance_id.
    for field, value in (
        ("repo", instance.repo),
        ("base_commit", instance.base_commit),
    ):
        if "\x00" in value:
            raise ValueError(f"{field} must not contain NUL bytes")


def _render_prompt_text(text: str, *, field: str) -> str:
    """Make NULs in free text visible in the single positional cosh argument."""
    if "\x00" not in text:
        return text

    # A NUL can be part of a reproducer but cannot cross the argv boundary.
    # Keep the original data for the manifest and leave literal escapes alone.
    logger.warning("PROMPT_NUL_ESCAPED field=%s", field)
    return text.replace("\x00", r"\x00")


def _custom_instructions(instance_id: str, prompts_dir: str | Path | None) -> str:
    """Render optional guidance here so the shared loader keeps its original text."""
    custom_prompt = load_custom_prompt(instance_id, prompts_dir=prompts_dir)
    if not custom_prompt:
        return ""
    guidance = _render_prompt_text(custom_prompt, field="custom_prompt")
    return f"<custom_instructions>\n\n{guidance}\n\n</custom_instructions>\n\n"


def build_prompt(
    instance: SWEInstance,
    work_dir: Path,
    container_name: str,
    *,
    agent_name: str = "cosh",
    use_skill: bool = False,
    skills_dir: str | Path | None = None,
    use_per_case_prompt: bool = False,
    prompts_dir: str | Path | None = None,
) -> str:
    """Build a prompt for Docker-backed agents with problem context and instructions.

    Embedded NULs in the problem and per-case guidance become printable
    escapes. A NUL in a repository name or base commit raises ValueError.
    """
    del agent_name
    _validate_prompt_inputs(
        instance,
        work_dir,
        container_name,
        use_skill=use_skill,
        use_per_case_prompt=use_per_case_prompt,
    )
    validate_prompt_resources(
        instance.instance_id,
        use_skill=use_skill,
        skills_dir=skills_dir,
        use_per_case_prompt=use_per_case_prompt,
        prompts_dir=prompts_dir,
    )

    prefix = ""
    if use_per_case_prompt:
        prefix = _custom_instructions(instance.instance_id, prompts_dir)
    elif use_skill:
        if builtin_skill_available(skills_dir=skills_dir):
            prefix = "Use the `swe-bench-patch-generation` skill for this task.\n\n"
        else:
            logger.warning("SKILL_GUIDANCE_SKIPPED reason=builtin_skill_missing")

    problem = _render_prompt_text(instance.problem_statement, field="problem_statement")
    docker_exec = f"docker exec -w {shlex.quote(str(work_dir))} {container_name} bash -c"
    activate_testbed = "source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed"
    return f"""{prefix}<pr_description>

Repository: {instance.repo}
Issue ID: {instance.instance_id}
Base Commit: {instance.base_commit}

{problem}
</pr_description>

<instructions>
Fix the issue described above.

## Environment

- Repository path on host: `{work_dir}`
- Docker container: `{container_name}`
- The repository is mounted into the container at the exact same absolute path: `{work_dir}`

### Execution model

There are two different execution contexts:

1. Host context
   - Use host-side non-shell file tools only.
   - Allowed on host: reading files, editing files, non-shell file search/navigation.
   - Host-side file edits under `{work_dir}` are immediately visible inside the container.

2. Container context
   - This is the ONLY valid shell/runtime environment for this task.
   - The container provides the correct runtime, dependencies, interpreter, and test environment.
   - The container already has a Conda environment named `testbed` for running Python and tests.
   - Therefore, every shell command must run inside the container.

## Hard rules
- NEVER run shell commands on the host against `{work_dir}`.
- ALWAYS run shell commands with:
  `{docker_exec} '<command>'`
- For Python or pytest commands, prefer:
  `{docker_exec} '{activate_testbed} && <command>'`
- Paths are identical on host and in container.
- If a command prints a path like `{work_dir}/foo/bar.py`, use that exact same path with host-side file tools.
- Do NOT translate paths.
- Do NOT use host shell even though the path is the same.
- Do NOT probe the Python environment with commands like `which python`, `python --version`, `pip list`, or `conda env list` unless strictly necessary.

Treat anything of the following form as a shell command and run it only in the container:
- `pytest`
- `conda`
- `git`
- any command entered into a terminal/shell

If it is a host-side file read/edit/search tool, it may operate directly on `{work_dir}`.
If it is a shell command, it MUST go through `docker exec`.

## Decision rule

Before every action, apply this rule:
- If the action is file reading/editing/search using non-shell tools, use the host path `{work_dir}` directly.
- If the action is any shell/terminal command, run it in the container.
- When unsure, treat it as a shell command and run it in the container.

## Examples

Valid:
- Read/edit `{work_dir}/pkg/module.py` with host-side file tools
- `{docker_exec} '{activate_testbed} && python -m pytest path/to/test.py -x -v'`
- `{docker_exec} 'pytest path/to/test.py -x -v'`
- `{docker_exec} 'git diff'`

Invalid:
- Running `pytest`, `python`, or `git` directly on the host
- Running `ls`, `find`, or `grep` directly on the host shell
- Rewriting container paths into different host paths
- Using host shell just because the path looks identical

## Submission

After fixing and verifying, generate a patch.

Do NOT include temporary test files or helper scripts in the final patch.
Do NOT call any submit tool.
</instructions>"""
