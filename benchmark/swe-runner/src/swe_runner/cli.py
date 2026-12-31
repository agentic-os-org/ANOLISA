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

"""CLI entry point for swe-runner."""

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.text import Text

from swe_runner.agents import AgentEnvironmentError, list_available_agent_names
from swe_runner.agents.openclaw.profile import conflicts_with_profile_inputs
from swe_runner.cli_commands import (
    CommandUsageError,
    analyze_traces_command,
    evaluate_patches_command,
    run_instances_command,
    validate_token_report_inputs,
)
from swe_runner.evaluation import EvaluationError, PredictionInputError
from swe_runner.run.execution.orchestrator import DuplicateInstanceError
from swe_runner.run.io.output_store import ResultScanError, RunResumeError
from swe_runner.trace_extraction import ExtractionError, SqliteUsageError, build_usage_report
from swe_runner.trace_extraction.matched_usage import matched_usage

app = typer.Typer(
    name="swe-runner",
    help="Unified SWE-bench runner with pluggable agents",
)
console = Console()


def _agent_help() -> str:
    return f"Agent name. Available: {', '.join(list_available_agent_names())}"


@app.callback()
def main() -> None:
    pass


@app.command()
def run(
    agent: str = typer.Option(..., "--agent", "-a", help=_agent_help()),
    subset: str = typer.Option(
        "lite",
        "--subset",
        "-s",
        help="Dataset subset (lite/verified/full/multilingual or custom path)",
    ),
    split: str = typer.Option("test", "--split", help="Dataset split"),
    output: str = typer.Option("./output", "--output", "-o", help="Output root directory"),
    timeout: int = typer.Option(1200, "--timeout", help="Agent timeout in seconds"),
    step_limit: int = typer.Option(0, "--step-limit", help="Max agent steps (0=unlimited)"),
    slice_range: str | None = typer.Option(None, "--slice", help="Instance slice (e.g., 0:5)"),
    filter_regex: str | None = typer.Option(None, "--filter", help="Regex filter for instance IDs"),
    instance_id: str | None = typer.Option(
        None, "--instance-id", "-i", help="Instance ID(s), comma-separated for multiple"
    ),
    instances_file: str | None = typer.Option(
        None, "--instances-file", help="UTF-8 file of instance IDs, one per line; excludes --instance-id"
    ),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of parallel workers (default: 1)"),
    docker_pull_registry: str | None = typer.Option(
        None,
        "--docker-pull-registry",
        help="Registry host to use as the source for docker pull.",
    ),
    use_skill: bool = typer.Option(
        False,
        "--use-skill",
        help="Enable SWE-bench skill guidance from --skills-dir; mutually exclusive with --per-case-prompt",
    ),
    skills_dir: str | None = typer.Option(
        None,
        "--skills-dir",
        help="Directory containing skills as <skill-name>/SKILL.md",
    ),
    tokenless: bool = typer.Option(
        False,
        "--tokenless",
        help="Enable tokenless/rtk helper injection for agents that support it",
    ),
    headroom: bool = typer.Option(
        False,
        "--headroom",
        help="Enable the Headroom context engine for agents that support it; mutually exclusive with --tokenless",
    ),
    per_case_prompt: bool = typer.Option(
        False,
        "--per-case-prompt",
        help="Enable per-instance prompt guidance from --prompts-dir; mutually exclusive with --use-skill",
    ),
    prompts_dir: str | None = typer.Option(
        None,
        "--prompts-dir",
        help="Directory containing per-instance prompt files named by instance_id",
    ),
    base_config: str | None = typer.Option(
        None,
        "--base-config",
        help="Agent base configuration file copied into every per-instance profile",
    ),
    temperature: float | None = typer.Option(
        None,
        "--temperature",
        help="Sampling temperature override; raise it above 0 to measure run-to-run variance",
    ),
    seed: int | None = typer.Option(
        None,
        "--seed",
        help="Sampling seed override; vary it across repeats, which only takes effect above temperature 0",
    ),
    redo: bool = typer.Option(False, "--redo", help="Re-run already completed instances"),
    retry_failed: bool = typer.Option(
        False,
        "--retry-failed",
        help="Retry unsuccessful saved runs while keeping successful runs; conflicts with --redo",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),
) -> None:
    """Run SWE-bench evaluation with the specified agent."""
    try:
        report = run_instances_command(
            agent=agent,
            subset=subset,
            split=split,
            output=output,
            timeout=timeout,
            step_limit=step_limit,
            slice_range=slice_range,
            filter_regex=filter_regex,
            instance_id=instance_id,
            instances_file=instances_file,
            workers=workers,
            docker_pull_registry=docker_pull_registry,
            use_skill=use_skill,
            skills_dir=skills_dir,
            tokenless=tokenless,
            headroom=headroom,
            per_case_prompt=per_case_prompt,
            prompts_dir=prompts_dir,
            base_config=base_config,
            temperature=temperature,
            seed=seed,
            redo=redo,
            retry_failed=retry_failed,
            verbose=verbose,
        )
    except (ResultScanError, RunResumeError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None
    except (CommandUsageError, DuplicateInstanceError, ValueError, OSError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None
    except AgentEnvironmentError as e:
        console.print("[red]Environment check failed:[/red]", Text(str(e)), soft_wrap=True)
        raise typer.Exit(code=1) from None
    except KeyError as e:
        console.print("[red]Error:[/red]", Text(str(e)), soft_wrap=True)
        raise typer.Exit(code=1) from None

    if report.total == 0:
        console.print("[yellow]No instances to process.[/yellow]")
        raise typer.Exit(code=0)

    console.print(f"\n[green]Done:[/green] {report.succeeded}/{report.total} succeeded")
    console.print("[green]Run metadata:[/green]", Text(str(report.metadata_path)), soft_wrap=True)

    # A batch where every instance failed (agent crashes, timeouts, prepare or
    # post-processing errors) produced no usable work. Pipelines that chain
    # `run` into `evaluate` must be able to detect this without parsing the
    # report, so exit non-zero instead of reporting success. Partial failures
    # keep the historical exit code 0; the report carries the details.
    if report.succeeded == 0:
        console.print(
            f"[red]All {report.total} instance(s) failed; check the run log before evaluating predictions.[/red]"
        )
        raise typer.Exit(code=1)


@app.command("sample-cases")
def sample_cases(
    count: int = typer.Option(..., "--count", min=1, help="Total number of cases to select"),
    output: str = typer.Option(..., "--output", "-o", help="New UTF-8 file for run --instances-file"),
    subset: str = typer.Option("lite", "--subset", "-s", help="Dataset subset or custom path"),
    split: str = typer.Option("test", "--split", help="Dataset split"),
    seed: int = typer.Option(0, "--seed", help="Seed for repository and case order"),
) -> None:
    """Sample SWE cases across repositories without launching an agent."""
    from swe_runner.common.models import DatasetConfig
    from swe_runner.run.sampling import sample_cases as write_sample

    try:
        write_sample(DatasetConfig(subset=subset, split=split), count, seed, output)
    except (KeyError, OSError, ValueError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None


@app.command()
def evaluate(
    predictions: str = typer.Option("./output/run/preds.json", "--predictions", "-p", help="Path to preds.json file"),
    subset: str = typer.Option(
        "lite",
        "--subset",
        "-s",
        help="Dataset alias (lite/verified/full/multilingual), custom dataset ID, or dataset path",
    ),
    split: str = typer.Option("test", "--split", help="Dataset split"),
    output: str = typer.Option("./output", "--output", "-o", help="Output root directory"),
    workers: int = typer.Option(4, "--workers", "-w", help="Number of parallel workers"),
    timeout: int = typer.Option(1800, "--timeout", help="Evaluation timeout in seconds per instance"),
    run_id: str | None = typer.Option(None, "--run-id", help="Unique run identifier (auto-generated if not set)"),
    cache_level: str = typer.Option("env", "--cache-level", help="Docker image cache level (none/base/env/instance)"),
    namespace: str = typer.Option(
        "swebench",
        "--namespace",
        help="Image namespace for evaluation instances; use 'swebench' for official prebuilt images or 'none' to build locally",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),
) -> None:
    """Evaluate generated patches using SWE-bench standard evaluation."""
    try:
        evaluate_patches_command(
            predictions=predictions,
            subset=subset,
            split=split,
            output=output,
            workers=workers,
            timeout=timeout,
            run_id=run_id,
            cache_level=cache_level,
            namespace=namespace,
            verbose=verbose,
        )
    except (CommandUsageError, EvaluationError, PredictionInputError, ValueError, OSError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None


@app.command("matched-usage")
def report_matched_usage(
    trace_root: str = typer.Option(..., "--trace-root", help="Directory containing recorded case traces."),
    model: list[str] = typer.Option(..., "--model", help="Exact model label. Repeat for each model to compare."),
) -> None:
    """Print mean tokens and steps per shared case as JSON."""
    try:
        report = matched_usage(trace_root, model)
    except (ExtractionError, ValueError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))


@app.command("analyze-traces")
def analyze_traces(
    trace_root: str | None = typer.Option(
        None,
        "--trace-root",
        help="Trace JSON root directory (default: <output>/analyze-traces/traces)",
    ),
    output: str = typer.Option("./output", "--output", "-o", help="Output root directory"),
    trim_ratio: float = typer.Option(0.1, "--trim-ratio", help="Tail trim ratio for trimmed means"),
    openclaw_profiles_dir: str | None = typer.Option(
        None,
        "--openclaw-profiles-dir",
        help="OpenClaw local profiles directory containing <profile>/agents/<agent>/sessions/*.jsonl",
    ),
    start: str | None = typer.Option(None, "--start", help="Trace window start timestamp (ISO-8601 or epoch)"),
    end: str = typer.Option("now", "--end", help="Trace window end timestamp (default: now)"),
    run_metadata: str | None = typer.Option(None, "--run-metadata", help="Path to run_metadata.json from run command"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview the resolved collection plan, trace root, and planned report paths as JSON"
        " without setting up logging, collecting traces, or writing reports",
    ),
) -> None:
    """Analyze recorded trace JSON files and export CSV summaries."""
    try:
        result = analyze_traces_command(
            trace_root=trace_root,
            output=output,
            trim_ratio=trim_ratio,
            openclaw_profiles_dir=openclaw_profiles_dir,
            start=start,
            end=end,
            run_metadata=run_metadata,
            dry_run=dry_run,
        )
    except (CommandUsageError, ExtractionError, ValueError, OSError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None

    if isinstance(result, dict):
        typer.echo(json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False))
        return

    if result.recorded_trace_count is not None:
        console.print(f"[green]Recorded traces:[/green] {result.recorded_trace_count}")
    console.print("[green]Per-trace CSV dir:[/green]", Text(str(result.detail_dir)), soft_wrap=True)
    console.print("[green]Per-case summary CSV:[/green]", Text(str(result.summary_csv)), soft_wrap=True)
    console.print("[green]Trace metrics CSV:[/green]", Text(str(result.trace_metrics_csv)), soft_wrap=True)
    console.print("[green]Per-model summary CSV:[/green]", Text(str(result.model_summary_csv)), soft_wrap=True)


def _conflicts_with_token_store(profiles: Path, destination: Path) -> bool:
    from swe_runner.trace_extraction.openclaw_sqlite import AGENT_STORE_GLOB

    # Superseded stores are absent from the totals but still belong to the run.
    exists = destination.exists()
    for store in profiles.glob(f"*/{AGENT_STORE_GLOB}"):
        if not store.is_file():
            continue
        if exists and destination.samefile(store):
            return True
        # A WAL can hold committed turns. Reserve SQLite's companion names
        # even between transactions, before creating any output directories.
        database = store.resolve()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = database.with_name(database.name + suffix)
            if destination.is_relative_to(sidecar) or (exists and sidecar.is_file() and destination.samefile(sidecar)):
                return True
    return False


def _write_token_report(output: Path, report: dict[str, Any]) -> None:
    """Publish a complete report without replacing any input transcript."""
    # Follow an existing report symlink without re-expanding relative './~/...' paths.
    destination = output.resolve()
    profiles = Path(report["profiles_root"])
    if conflicts_with_profile_inputs(profiles, destination):
        raise SqliteUsageError(f"report output would change profile metadata or discovery: {output}")
    if _conflicts_with_token_store(profiles, destination):
        raise SqliteUsageError(f"report output refers to an input SQLite store or its sidecar: {output}")
    previous_mode = None
    if destination.exists():
        if not destination.is_file():
            raise OSError(f"report output is not a regular file: {output}")
        if not os.access(destination, os.W_OK):
            raise PermissionError(f"report output is not writable: {output}")
        previous_mode = destination.stat().st_mode & 0o777

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".token-report-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if previous_mode is not None:
            os.chmod(temporary, previous_mode)
        os.replace(temporary, destination)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise


@app.command("token-report")
def token_report(
    profiles_dir: str = typer.Option(..., "--profiles-dir", help="OpenClaw profiles root of a finished run"),
    arm: str = typer.Option(..., "--arm", help="Arm label recorded in the report, e.g. a-baseline"),
    output: str = typer.Option(..., "--output", "-o", help="Path to write report.json"),
) -> None:
    """Write per-arm token totals read from OpenClaw's SQLite transcript stores.

    Exits non-zero when an instance's per-turn sum disagrees with the aggregate the
    agent recorded for the same session: the numbers stay in the report so the
    disagreement can be inspected, but they must not pass as corroborated.
    If a store contains billed turns from multiple sessions or two profiles
    refer to the same SQLite store, the command exits non-zero before writing
    a report. Use a regular output file separate from the SQLite stores,
    their -wal, -shm and -journal files, run metadata and profile owner markers.
    Failed writes leave the previous report intact.
    """
    try:
        expanded_profiles_dir, validated_arm, expanded_output = validate_token_report_inputs(
            profiles_dir=profiles_dir,
            arm=arm,
            output=output,
        )
        report = build_usage_report(arm=validated_arm, profiles_root=expanded_profiles_dir)
        _write_token_report(expanded_output, report)
    except (CommandUsageError, SqliteUsageError, OSError) as e:
        console.print(f"Error: {e}", style="red", markup=False, emoji=False, soft_wrap=True)
        raise typer.Exit(code=1) from None

    totals = report["totals"]
    assert isinstance(totals, dict)
    console.print("[green]Token report:[/green]", Text(str(expanded_output)), soft_wrap=True)
    console.print(
        f"instances={totals['instances']} requests={totals['requests']} prompt_tokens={totals['prompt_tokens']}"
    )
    console.print("[dim]prompt_tokens = sum(input + cacheRead); read it together with requests[/dim]")

    without_aggregate = totals["instances_without_aggregate"]
    if without_aggregate:
        console.print(
            "[yellow]No aggregate to cross-check (uncorroborated):[/yellow]",
            Text(", ".join(without_aggregate)),
            soft_wrap=True,
        )

    disagreeing = totals["instances_with_disagreeing_aggregate"]
    if disagreeing:
        console.print(
            "[red]Per-turn sum disagrees with the recorded aggregate:[/red]",
            Text(", ".join(disagreeing)),
            soft_wrap=True,
        )
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
