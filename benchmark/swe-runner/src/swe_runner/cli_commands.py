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

"""Command handlers behind the Typer CLI."""

from __future__ import annotations

import datetime
import importlib
import logging
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from swe_runner.agents.registry import (
    format_unknown_agent_error,
    is_known_agent,
    requested_agent_run_options,
    validate_agent_run_options,
)
from swe_runner.common.dataset_registry import resolve_dataset_source
from swe_runner.common.logging_config import log_filename, setup_logging
from swe_runner.common.models import AgentConfig, DatasetConfig, EvaluationConfig, OutputConfig, Settings
from swe_runner.evaluation import run_evaluation as run_patch_evaluation
from swe_runner.run.dataset import check_run_dataset_alias, load_dataset
from swe_runner.run.execution.orchestrator import select_batch
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.report import RunReport
from swe_runner.run.session import RunSession
from swe_runner.trace_extraction import TraceCollectionPlan, write_trace_analysis_csvs
from swe_runner.trace_extraction.analysis import validate_trim_ratio
from swe_runner.trace_extraction.export import is_trace_csv_output
from swe_runner.trace_extraction.openclaw_sqlite import validate_report_arm

logger = logging.getLogger(__name__)

RUN_OUTPUT_SUBDIR = "run"
EVALUATE_OUTPUT_SUBDIR = "evaluate"
ANALYZE_TRACES_OUTPUT_SUBDIR = "analyze-traces"
MODEL_SUMMARY_FILENAME = "trace_model_summary.csv"


class CommandUsageError(ValueError):
    """Raised when CLI arguments are valid Typer values but invalid together."""


def _format_settings_validation_error(exc: ValidationError) -> str:
    """Format the first Pydantic settings validation error using CLI flag names."""
    errors = exc.errors(include_url=False)
    if not errors:
        return str(exc)
    first = errors[0]
    loc = first.get("loc", ())
    field = str(loc[-1]) if loc else ""
    option = "--agent" if field == "name" else (f"--{field.replace('_', '-')}" if field else "")
    message = str(first.get("msg", exc))
    return f"Invalid {option}: {message}" if option else message


@dataclass(frozen=True)
class TraceAnalysisCommandResult:
    """Files produced by the trace analysis command."""

    recorded_trace_count: int | None
    detail_dir: Path
    summary_csv: Path
    trace_metrics_csv: Path

    @property
    def model_summary_csv(self) -> Path:
        """Model budget report alongside the per-instance summary."""
        return self.summary_csv.with_name(MODEL_SUMMARY_FILENAME)


def command_output_dir(output_root: str | Path, command_name: str) -> Path:
    """Return the per-command output directory under an output root."""
    return _resolve_cli_path(output_root, option="--output") / command_name


def _read_instance_list(path: str | Path) -> list[str]:
    expanded_path = _resolve_cli_path(path, option="--instances-file")
    _validate_file_target(
        path,
        expanded_path,
        option="--instances-file",
        directory_error=f"Cannot read --instances-file {expanded_path}: path is a directory",
    )
    try:
        with expanded_path.open("r", encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeError) as exc:
        raise CommandUsageError(f"Cannot read --instances-file {expanded_path}: {exc}") from exc
    raw_ids: list[str] = []
    raw_lines = text.split("\n")
    last_index = len(raw_lines) - 1
    for index, raw_line in enumerate(raw_lines):
        line = raw_line[:-1] if index < last_index and raw_line.endswith("\r") else raw_line
        if _contains_forbidden_id_chars(line):
            raise CommandUsageError(
                f"Invalid --instances-file: instance IDs in {expanded_path} must not contain control characters"
            )
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        raw_ids.append(value)
    instance_ids = list(dict.fromkeys(raw_ids))
    if not instance_ids:
        raise CommandUsageError(f"--instances-file {expanded_path} contains no instance IDs")
    return instance_ids


def run_instances_command(
    *,
    agent: str,
    subset: str,
    split: str,
    output: str | Path,
    timeout: int,
    step_limit: int,
    slice_range: str | None,
    filter_regex: str | None,
    instance_id: str | None,
    instances_file: str | Path | None = None,
    workers: int,
    docker_pull_registry: str | None,
    use_skill: bool,
    skills_dir: str | Path | None = None,
    tokenless: bool,
    headroom: bool = False,
    per_case_prompt: bool,
    prompts_dir: str | Path | None = None,
    base_config: str | Path | None = None,
    temperature: float | None = None,
    seed: int | None = None,
    redo: bool,
    verbose: bool,
    retry_failed: bool = False,
    dry_run: bool = False,
) -> RunReport | dict[str, object]:
    """Preview the selected batch or execute a run session and return its report."""
    if redo and retry_failed:
        raise CommandUsageError("--redo and --retry-failed are mutually exclusive")
    settings = build_run_settings(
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
    )
    store = RunOutputStore(settings.output.output_dir)
    inputs = (
        (
            "--instances-file",
            _resolve_cli_path(instances_file, option="--instances-file") if instances_file is not None else None,
        ),
        _run_config_input(settings.agent),
        ("--subset", _local_dataset(settings.dataset.subset)),
    )
    # Check before resume interprets an input as a previous run's output.
    log = settings.output.output_dir / log_filename(RUN_OUTPUT_SUBDIR)
    for target in (log, store.predictions_path, store.run_metadata_path):
        _check_output_inputs(target, *inputs)
    store.check_resume(settings.agent.name)
    if dry_run:
        try:
            selected = load_dataset(settings.dataset)
        except (KeyError, OSError, ValueError) as exc:
            raise CommandUsageError(f"Cannot preview dataset: {exc}") from exc
        pending, skipped = select_batch(selected, store, settings.agent.name, redo=redo, retry_failed=retry_failed)
        return {
            "selected_count": len(selected),
            "pending_ids": [case.instance_id for case in pending],
            "skipped_ids": skipped,
        }

    setup_logging(settings.output.output_dir, verbose=verbose, suffix=RUN_OUTPUT_SUBDIR)
    return RunSession(settings, redo=redo, retry_failed=retry_failed).execute()


def build_run_settings(
    *,
    agent: str,
    subset: str,
    split: str,
    output: str | Path,
    timeout: int,
    step_limit: int,
    slice_range: str | None,
    filter_regex: str | None,
    instance_id: str | None,
    instances_file: str | Path | None = None,
    workers: int,
    docker_pull_registry: str | None,
    use_skill: bool,
    skills_dir: str | Path | None = None,
    tokenless: bool,
    headroom: bool = False,
    per_case_prompt: bool,
    prompts_dir: str | Path | None = None,
    base_config: str | Path | None = None,
    temperature: float | None = None,
    seed: int | None = None,
) -> Settings:
    """Build validated run settings from CLI values."""
    if not is_known_agent(agent):
        raise CommandUsageError(format_unknown_agent_error(agent))
    if use_skill and per_case_prompt:
        raise CommandUsageError("--use-skill and --per-case-prompt are mutually exclusive")
    if tokenless and headroom:
        raise CommandUsageError("--tokenless and --headroom are mutually exclusive")
    try:
        check_run_dataset_alias(subset)
        validate_agent_run_options(
            agent,
            requested_agent_run_options(
                tokenless=tokenless,
                headroom=headroom,
                base_config=base_config,
                temperature=temperature,
                seed=seed,
            ),
        )
    except ValueError as exc:
        raise CommandUsageError(str(exc)) from exc

    run_output_dir = command_output_dir(output, RUN_OUTPUT_SUBDIR)
    _validate_directory_target(run_output_dir, option="--output")
    resolved_skills_dir = _resolve_cli_dir(skills_dir, option="--skills-dir")
    resolved_prompts_dir = _resolve_cli_dir(prompts_dir, option="--prompts-dir")
    resolved_base_config = _resolve_cli_file(base_config, option="--base-config")

    if filter_regex:
        try:
            re.compile(filter_regex)
        except (re.error, OverflowError, RecursionError) as exc:
            raise CommandUsageError("Invalid --filter regular expression") from exc

    if instances_file is not None and instance_id is not None:
        raise CommandUsageError("--instances-file and --instance-id are mutually exclusive")
    instance_ids = None
    if instances_file is not None:
        instance_ids = _read_instance_list(instances_file)
    elif instance_id is not None:
        if _contains_forbidden_id_chars(instance_id):
            raise CommandUsageError("Invalid --instance-id: instance IDs must not contain control characters")
        raw_ids = [item.strip() for item in instance_id.split(",")]
        if not all(raw_ids):
            raise CommandUsageError("--instance-id cannot contain an empty ID")
        instance_ids = list(dict.fromkeys(raw_ids))
    try:
        return Settings(
            agent=AgentConfig(
                name=agent,
                timeout=timeout,
                step_limit=step_limit,
                workers=workers,
                docker_pull_registry=docker_pull_registry,
                use_skill=use_skill,
                skills_dir=resolved_skills_dir,
                tokenless=tokenless,
                headroom=headroom,
                per_case_prompt=per_case_prompt,
                prompts_dir=resolved_prompts_dir,
                base_config=resolved_base_config,
                temperature=temperature,
                seed=seed,
            ),
            dataset=DatasetConfig(
                subset=subset,
                split=split,
                filter_regex=filter_regex,
                slice_range=slice_range,
                instance_ids=instance_ids,
            ),
            output=OutputConfig(output_dir=run_output_dir),
        )
    except ValidationError as exc:
        raise CommandUsageError(_format_settings_validation_error(exc)) from exc


def build_evaluation_config(
    *,
    subset: str,
    split: str,
    workers: int,
    timeout: int,
    run_id: str | None,
    cache_level: str,
    namespace: str | None = "swebench",
) -> EvaluationConfig:
    """Build validated evaluation options from CLI values."""
    actual_run_id = (
        run_id if run_id is not None else f"eval-{datetime.datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex}"
    )
    try:
        return EvaluationConfig.model_validate(
            {
                "subset": subset,
                "split": split,
                "workers": workers,
                "timeout": timeout,
                "run_id": actual_run_id,
                "cache_level": cache_level,
                "namespace": namespace,
            }
        )
    except ValidationError as exc:
        raise CommandUsageError(_format_settings_validation_error(exc)) from exc


def _run_config_input(agent: AgentConfig) -> tuple[str, Path | None]:
    if agent.base_config is not None or agent.name != "openclaw":
        return "--base-config", agent.base_config

    # The profile manager can select a config even without --base-config.
    from swe_runner.agents.openclaw.config import resolve_openclaw_config_path

    try:
        return "OpenClaw base config", resolve_openclaw_config_path()
    except (OSError, RuntimeError) as exc:
        raise CommandUsageError(f"Cannot resolve OpenClaw base config: {exc}") from exc


def _local_dataset(subset: str) -> Path | None:
    dataset = Path(resolve_dataset_source(subset, anchor_local=True))
    return dataset if dataset.is_absolute() else None


def _check_output_inputs(target: Path, *inputs: tuple[str, Path | None]) -> None:
    for option, source in inputs:
        if source is None:
            continue
        try:
            collision = target.samefile(source)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CommandUsageError(f"Cannot check {option} against {target}: {exc}") from exc
        if collision:
            raise CommandUsageError(
                f"{target.name} would overwrite {option}. Choose a different --output. Output path: {target}"
            )


def evaluate_patches_command(
    *,
    predictions: str | Path,
    subset: str,
    split: str,
    output: str | Path,
    workers: int,
    timeout: int,
    run_id: str | None,
    cache_level: str,
    namespace: str,
    verbose: bool,
) -> None:
    """Evaluate generated patches with the SWE-bench evaluator."""
    config = build_evaluation_config(
        subset=subset,
        split=split,
        workers=workers,
        timeout=timeout,
        run_id=run_id,
        cache_level=cache_level,
        namespace=namespace,
    )
    expanded_predictions = _resolve_cli_path(predictions, option="--predictions")
    _validate_file_target(predictions, expanded_predictions, option="--predictions")
    expanded_output = _resolve_cli_path(output, option="--output")
    evaluate_output = expanded_output / EVALUATE_OUTPUT_SUBDIR
    _validate_directory_target(evaluate_output, option="--output")

    if not expanded_predictions.exists():
        raise CommandUsageError(f"Predictions file not found: {expanded_predictions}")

    resolved_predictions = expanded_predictions.resolve()
    _check_output_inputs(
        evaluate_output / log_filename(EVALUATE_OUTPUT_SUBDIR),
        ("--predictions", resolved_predictions),
        ("--subset", _local_dataset(config.subset)),
    )
    setup_logging(evaluate_output, verbose=verbose, suffix=EVALUATE_OUTPUT_SUBDIR)

    logger.info(
        "EVALUATE_START predictions=%s subset=%s split=%s output_root=%s output=%s workers=%s run_id=%s namespace=%s",
        resolved_predictions,
        config.subset,
        config.split,
        expanded_output,
        evaluate_output,
        config.workers,
        config.run_id,
        config.namespace,
    )
    run_patch_evaluation(
        resolved_predictions,
        evaluate_output,
        subset=config.subset,
        split=config.split,
        workers=config.workers,
        timeout=config.timeout,
        run_id=config.run_id,
        cache_level=config.cache_level,
        namespace=config.namespace,
    )


def analyze_traces_command(
    *,
    trace_root: str | Path | None,
    output: str | Path,
    trim_ratio: float,
    openclaw_profiles_dir: str | Path | None,
    start: str | None,
    end: str,
    run_metadata: str | Path | None,
    dry_run: bool = False,
) -> TraceAnalysisCommandResult | dict[str, object]:
    """Collect available traces and export analysis CSV files."""
    # Collection publishes numbered traces that a retry would count again.
    validate_trim_ratio(trim_ratio)
    expanded_output = _resolve_cli_path(output, option="--output")
    expanded_trace_root = _resolve_cli_path(trace_root, option="--trace-root") if trace_root is not None else None
    expanded_profiles_dir = (
        _resolve_cli_path(openclaw_profiles_dir, option="--openclaw-profiles-dir")
        if openclaw_profiles_dir is not None
        else None
    )
    expanded_run_metadata = (
        _resolve_cli_path(run_metadata, option="--run-metadata") if run_metadata is not None else None
    )
    analyze_output = expanded_output / ANALYZE_TRACES_OUTPUT_SUBDIR
    effective_trace_root = expanded_trace_root if expanded_trace_root is not None else analyze_output / "traces"

    _validate_directory_target(analyze_output, option="--output")
    _validate_directory_target(
        effective_trace_root,
        option="--trace-root" if expanded_trace_root is not None else "--output",
    )
    if expanded_profiles_dir is not None:
        _validate_directory_target(expanded_profiles_dir, option="--openclaw-profiles-dir")

    plan = TraceCollectionPlan.resolve(
        start=start,
        end=end,
        run_metadata_path=expanded_run_metadata,
        openclaw_profiles_dir=expanded_profiles_dir,
    )
    if dry_run:
        return build_trace_analysis_preview(trace_root=expanded_trace_root, output=expanded_output, plan=plan)

    log = analyze_output / log_filename(ANALYZE_TRACES_OUTPUT_SUBDIR)
    _check_output_inputs(log, ("--run-metadata", expanded_run_metadata))
    # Opening the log truncates it before either reader can inspect its input.
    if log.exists():
        for source in plan.input_files(effective_trace_root):
            _check_output_inputs(log, (f"trace input {source}", source))
    if expanded_run_metadata is not None:
        try:
            if is_trace_csv_output(expanded_run_metadata, analyze_output):
                raise CommandUsageError("Trace CSV export would overwrite --run-metadata. Choose a different --output.")
        except (OSError, RuntimeError) as exc:
            raise CommandUsageError(f"Cannot check --run-metadata against {analyze_output}: {exc}") from exc
    setup_logging(analyze_output, suffix=ANALYZE_TRACES_OUTPUT_SUBDIR)

    trace_files = plan.collect(effective_trace_root)
    detail_dir, summary_csv = write_trace_analysis_csvs(
        trace_root=effective_trace_root,
        output_dir=analyze_output,
        trim_ratio=trim_ratio,
        trace_files=trace_files,
    )
    return TraceAnalysisCommandResult(
        recorded_trace_count=len(trace_files) if trace_files is not None else None,
        detail_dir=detail_dir,
        summary_csv=summary_csv,
        trace_metrics_csv=analyze_output / "trace_metrics" / "trace_metrics.csv",
    )


def _has_available_home(raw: str) -> bool:
    """Return True if the home directory referenced by a leading '~' is available."""
    seps = ("/", "\\") if os.name == "nt" else ("/",)
    is_current_user = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
    if os.name == "nt":
        if "USERPROFILE" in os.environ:
            return bool(os.environ["USERPROFILE"].strip())
        if "HOMEPATH" in os.environ:
            return bool(os.environ["HOMEPATH"].strip())
        return is_current_user and bool(os.environ.get("HOME", "").strip())
    if is_current_user:
        if "HOME" in os.environ:
            return bool(os.environ["HOME"].strip())
        try:
            pwd = importlib.import_module("pwd")
            getuid = getattr(os, "getuid", None)
            if getuid is None:
                return False
            return bool(pwd.getpwuid(getuid()).pw_dir.strip())
        except (ImportError, KeyError, AttributeError):
            return False
    sep_index = raw.find("/")
    username = raw[1:] if sep_index < 0 else raw[1:sep_index]
    try:
        pwd = importlib.import_module("pwd")
        return bool(pwd.getpwnam(username).pw_dir.strip())
    except (ImportError, KeyError, AttributeError):
        return False


def _contains_control_chars(raw: str) -> bool:
    """Return True when *raw* contains any Unicode Cc control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in raw)


def _contains_forbidden_id_chars(raw: str) -> bool:
    """Return True when *raw* contains Unicode control or line/paragraph separator characters."""
    return any(unicodedata.category(ch) in {"Cc", "Zl", "Zp"} for ch in raw)


def _path_separators() -> tuple[str, ...]:
    """Return active platform path separators."""
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _validate_directory_target(path: Path, *, option: str) -> None:
    """Reject *path* when it or any existing ancestor is not a directory."""
    current: Path | None = path
    while current is not None:
        try:
            lstat_info = os.lstat(current)
        except NotADirectoryError as exc:
            raise CommandUsageError(f"Invalid {option}: parent of {path} is not a directory") from exc
        except OSError:
            parent = current.parent
            current = None if parent == current else parent
            continue
        if stat.S_ISLNK(lstat_info.st_mode):
            try:
                target_info = current.stat()
            except OSError as exc:
                raise CommandUsageError(f"Invalid {option}: {current} is not an accessible directory") from exc
            if not stat.S_ISDIR(target_info.st_mode):
                raise CommandUsageError(f"Invalid {option}: {current} is not a directory")
            return
        if not stat.S_ISDIR(lstat_info.st_mode):
            raise CommandUsageError(f"Invalid {option}: {current} is not a directory")
        return


def _is_directory_syntax(raw: str, path: Path) -> bool:
    """Return True when *raw* or *path* syntactically denotes a directory target."""
    seps = _path_separators()
    return (
        raw == "~"
        or raw.endswith(seps)
        or raw in (".", "..")
        or any(raw.endswith((f"{sep}.", f"{sep}..")) for sep in seps)
        or os.fspath(path).endswith(seps)
    )


def _resolve_cli_dir(value: str | Path | None, *, option: str) -> Path | None:
    if value is None:
        return None
    path = _resolve_cli_path(value, option=option)
    _validate_directory_target(path, option=option)
    return path


def _resolve_cli_file(value: str | Path | None, *, option: str) -> Path | None:
    if value is None:
        return None
    path = _resolve_cli_path(value, option=option)
    _validate_file_target(value, path, option=option)
    return path


def _validate_file_target(
    raw_value: str | Path,
    path: Path,
    *,
    option: str,
    directory_error: str | None = None,
) -> None:
    """Reject *path* when it names a directory or sits under a non-directory ancestor."""
    raw = os.fspath(raw_value)
    dir_message = directory_error or f"Invalid {option}: {path} must be a file path, not a directory"
    if _is_directory_syntax(raw, path):
        raise CommandUsageError(dir_message)
    try:
        lstat_info = os.lstat(path)
    except NotADirectoryError as exc:
        raise CommandUsageError(f"Invalid {option}: parent of {path} is not a directory") from exc
    except FileNotFoundError:
        if path.parent != path:
            _validate_directory_target(path.parent, option=option)
        return
    except OSError:
        return
    if stat.S_ISLNK(lstat_info.st_mode):
        if path.is_dir():
            raise CommandUsageError(dir_message)
        return
    if stat.S_ISDIR(lstat_info.st_mode):
        raise CommandUsageError(dir_message)


def _resolve_cli_path(value: str | Path, *, option: str) -> Path:
    """Validate and expand a CLI path without trimming spaces or expanding './~/...'."""
    raw = os.fspath(value)
    if not raw.strip():
        raise CommandUsageError(f"Invalid {option}: path must be non-empty")
    if _contains_control_chars(raw):
        raise CommandUsageError(f"Invalid {option}: path must not contain control characters")
    if not raw.startswith("~"):
        path = Path(raw)
        # Path("./~/out") drops "./", leaving a leading "~" that downstream
        # .expanduser() calls would misinterpret as HOME; anchor it to cwd.
        if str(path).startswith("~"):
            return Path.cwd() / path
        return path
    if not _has_available_home(raw):
        raise CommandUsageError(f"Invalid {option}: cannot expand home directory in {raw!r}")
    try:
        expanded = os.path.expanduser(raw)
    except RuntimeError as exc:
        raise CommandUsageError(f"Invalid {option}: cannot expand home directory in {raw!r}") from exc
    if expanded.startswith("~"):
        home_env = os.environ.get("HOME", "")
        seps = ("/", "\\") if os.name == "nt" else ("/",)
        if (
            os.name == "nt"
            and home_env.strip()
            and not _contains_control_chars(home_env)
            and (raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps))
        ):
            suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
            return Path(home_env) / suffix if suffix else Path(home_env)
        raise CommandUsageError(f"Invalid {option}: cannot expand home directory in {raw!r}")
    if _contains_control_chars(expanded):
        raise CommandUsageError(f"Invalid {option}: cannot expand home directory in {raw!r}")
    return Path(expanded)


def validate_token_report_inputs(
    *,
    profiles_dir: str | Path,
    arm: str,
    output: str | Path,
) -> tuple[Path, str, Path]:
    """Validate and resolve token-report inputs before scanning SQLite stores."""
    try:
        validated_arm = validate_report_arm(arm)
    except ValueError as exc:
        raise CommandUsageError(f"Invalid --arm: {exc}") from exc

    expanded_profiles_dir = _resolve_cli_path(profiles_dir, option="--profiles-dir")
    expanded_output = _resolve_cli_path(output, option="--output")
    _validate_directory_target(expanded_profiles_dir, option="--profiles-dir")
    if _is_directory_syntax(os.fspath(output), expanded_output):
        raise CommandUsageError(f"Invalid --output: {expanded_output} must be a file path, not a directory")
    try:
        lstat_info = os.lstat(expanded_output)
    except NotADirectoryError as exc:
        raise CommandUsageError(f"Invalid --output: parent of {expanded_output} is not a directory") from exc
    except FileNotFoundError:
        lstat_info = None
    except OSError as exc:
        raise CommandUsageError(f"Invalid --output: cannot access {expanded_output}: {exc}") from exc
    if lstat_info is not None and stat.S_ISLNK(lstat_info.st_mode):
        try:
            os.stat(expanded_output)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CommandUsageError(f"Invalid --output: cannot resolve {expanded_output}: {exc}") from exc
    try:
        destination = expanded_output.resolve()
    except (OSError, RuntimeError) as exc:
        raise CommandUsageError(f"Invalid --output: cannot resolve {expanded_output}: {exc}") from exc
    try:
        dest_stat = destination.stat()
    except FileNotFoundError:
        dest_stat = None
    except OSError as exc:
        raise CommandUsageError(f"Invalid --output: cannot access {expanded_output}: {exc}") from exc
    if dest_stat is not None:
        if not stat.S_ISREG(dest_stat.st_mode):
            raise OSError(f"report output is not a regular file: {expanded_output}")
    else:
        if expanded_output.parent != expanded_output:
            _validate_directory_target(expanded_output.parent, option="--output")
        if destination.parent != destination and destination.parent != expanded_output.parent:
            _validate_directory_target(destination.parent, option="--output")
    return expanded_profiles_dir, validated_arm, expanded_output


def build_trace_analysis_preview(
    *,
    trace_root: str | Path | None,
    output: str | Path,
    plan: TraceCollectionPlan,
) -> dict[str, object]:
    """Build the JSON-serializable dry-run preview of a trace analysis command.

    Describes the resolved collection plan, effective trace root, and planned
    report paths without collecting traces, setting up logging, or writing files.
    """
    analyze_output = command_output_dir(output, ANALYZE_TRACES_OUTPUT_SUBDIR)
    effective_trace_root = (
        _resolve_cli_path(trace_root, option="--trace-root") if trace_root is not None else analyze_output / "traces"
    )
    return {
        "trace_root": str(effective_trace_root),
        "planned_report_paths": {
            "detail_dir": str(analyze_output / "trace_details"),
            "summary_csv": str(analyze_output / "trace_summary.csv"),
            "trace_metrics_csv": str(analyze_output / "trace_metrics" / "trace_metrics.csv"),
            "model_summary_csv": str(analyze_output / MODEL_SUMMARY_FILENAME),
        },
        "collection_plan": {
            "should_collect": plan.should_collect,
            "start_ns": plan.start_ns,
            "end_ns": plan.end_ns,
            "profiles_root": None if plan.profiles_root is None else str(plan.profiles_root),
            "profile_dirs": None if plan.profile_dirs is None else sorted(str(item) for item in plan.profile_dirs),
            "instance_ids": None if plan.instance_ids is None else sorted(plan.instance_ids),
            "session_ids": None if plan.session_ids is None else sorted(plan.session_ids),
            "source_name": plan.source_name,
        },
    }
