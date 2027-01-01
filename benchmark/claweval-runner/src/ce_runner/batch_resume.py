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

"""Incremental batch checkpointing and resume/retry-failed support for ce-runner."""

from __future__ import annotations

import copy
import json
import math
import os
import stat
import tempfile
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

CHECKPOINT_SCHEMA_VERSION = 1
CHECKPOINT_FILENAME = "batch_checkpoint.json"
SEARCH_WARNING = "SERP_DEV_KEY not set — web_search returns empty results"


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator."""
    if n <= 0 or c <= 0 or k <= 0:
        return 0.0
    if c >= n or n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


class _CheckpointEncoder(json.JSONEncoder):
    """Batch small JSON fragments without building a second copy of a report."""

    def iterencode(self, o: Any, _one_shot: bool = False) -> Iterator[str]:
        # json.dump writes each token separately through NamedTemporaryFile.
        # Bound the extra buffer in characters and pass large strings through.
        parts: list[str] = []
        size = 0
        for part in super().iterencode(o, _one_shot):
            if size + len(part) > 16 * 1024:
                if parts:
                    yield "".join(parts)
                    parts.clear()
                    size = 0
                yield part
            else:
                parts.append(part)
                size += len(part)
        if parts:
            yield "".join(parts)


def atomic_write_json(path: str | Path, payload: Any, *, mode: int = 0o600) -> None:
    """Atomically write UTF-8 JSON to *path* via a sibling temp file + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            # POSIX path bytes can surface as lone surrogates. Preserve those as
            # JSON escapes without changing the UTF-8 spelling of ordinary text.
            errors="backslashreplace",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, indent=2, ensure_ascii=False, cls=_CheckpointEncoder)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return bool(value.strip()) and not _has_control_chars(value) and path.is_absolute()


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by leading ``~`` is usable."""
    is_current = _is_current_user_tilde(raw)
    if os.name == "nt":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if _has_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if not is_current:
        if raw.startswith("~\\"):
            return False
        try:
            import pwd

            getpwnam = getattr(pwd, "getpwnam", None)
            return callable(getpwnam) and _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    if "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        return _valid_home(str(Path.home()))
    except RuntimeError:
        return False


def _coerce_resume_path(resume_from: object) -> str | None:
    if isinstance(resume_from, str):
        return resume_from
    if isinstance(resume_from, os.PathLike):
        raw = os.fspath(resume_from)
        return raw if isinstance(raw, str) else None
    return None


def normalize_resume_path(resume_from: str | os.PathLike[str]) -> str:
    """Validate syntax and expand leading ``~`` for ``--resume-from`` without trimming."""
    raw = _coerce_resume_path(resume_from)
    if raw is None:
        raise ValueError("--resume-from must be a non-empty directory path")
    if _has_control_chars(raw):
        raise ValueError("--resume-from must not contain control characters")
    if not raw.strip():
        raise ValueError("--resume-from must be a non-empty directory path")
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError("Cannot resolve --resume-from: home directory is unavailable or blank")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(
                    "Cannot resolve --resume-from: home directory is unavailable or blank"
                ) from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _valid_home(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise ValueError(
                        "Cannot resolve --resume-from: home directory is unavailable or blank"
                    )
            if not _valid_home(expanded):
                raise ValueError("Cannot resolve --resume-from: home directory is unavailable or blank")
            return expanded
    # Preserve literal whitespace and anchor ./~/..., Windows ~user, and POSIX ~\... to cwd.
    candidate = Path(raw)
    if not candidate.is_absolute() and candidate.parts and candidate.parts[0].startswith("~"):
        return str(Path.cwd() / candidate)
    return raw


def _check_missing_resume_ancestors(candidate: Path, resume_from: object) -> None:
    for ancestor in candidate.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError:
            raise ValueError(f"Resume path has a non-directory ancestor: {ancestor}") from None
        except OSError as exc:
            raise ValueError(f"Cannot resolve --resume-from {resume_from!r}: {exc}") from exc
        if stat.S_ISLNK(anc_st.st_mode):
            try:
                anc_st = os.stat(ancestor)
            except FileNotFoundError:
                raise ValueError(f"Resume path has a non-directory ancestor: {ancestor}") from None
            except OSError as exc:
                raise ValueError(f"Cannot resolve --resume-from {resume_from!r}: {exc}") from exc
        if not stat.S_ISDIR(anc_st.st_mode):
            raise ValueError(f"Resume path has a non-directory ancestor: {ancestor}") from None
        break


def validate_resume_args(
    resume_from: str | os.PathLike[str] | None, retry_failed: bool
) -> str | None:
    """Validate --resume-from and --retry-failed CLI arguments before batch setup."""
    raw = _coerce_resume_path(resume_from)
    if raw is not None and _has_control_chars(raw):
        raise ValueError("--resume-from must not contain control characters")
    if retry_failed and (raw is None or not raw.strip()):
        raise ValueError("--retry-failed requires --resume-from DIR")
    if resume_from is None:
        return None
    candidate = Path(normalize_resume_path(resume_from))
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        _check_missing_resume_ancestors(candidate, resume_from)
        raise ValueError(f"Resume directory not found: {resume_from}") from None
    except NotADirectoryError as exc:
        raise ValueError(f"Resume path has a non-directory ancestor: {resume_from}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot resolve --resume-from {resume_from!r}: {exc}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(candidate)
        except FileNotFoundError:
            raise ValueError(f"Resume directory not found: {resume_from}") from None
        except NotADirectoryError as exc:
            raise ValueError(f"Resume path has a non-directory ancestor: {resume_from}") from exc
        except OSError as exc:
            raise ValueError(f"Cannot resolve --resume-from {resume_from!r}: {exc}") from exc
    if not stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"Resume path is not a directory: {resume_from}")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"Resume directory not found: {resume_from}") from None
    except NotADirectoryError as exc:
        raise ValueError(f"Resume path has a non-directory ancestor: {resume_from}") from exc
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot resolve --resume-from {resume_from!r}: {exc}") from exc
    return str(resolved)


def _validated_task_id(task_id: Any, source: str) -> str:
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError(f"{source}: expected non-empty string task_id")
    return task_id


def _check_selected_task(task_id: str, selected: Collection[str]) -> None:
    # Older writers could emit an empty list when task metadata was unavailable.
    if selected and task_id not in selected:
        raise ValueError(f"Checkpoint entry for {task_id!r} is outside selected_tasks")


def _is_valid_trial_number(value: Any, max_trials: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= max_trials
    )


def _is_unit_score(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and 0 <= value <= 1
    except OverflowError:
        # An integer beyond float range is not a usable score.
        return False


def _validate_recorded_outcome(task_id: str, trial: Mapping[str, Any], source: str) -> None:
    """Reject a recorded trial whose outcome fields carry the wrong type.

    Only the trial number was validated before, so a malformed ``passed`` such
    as the string ``"false"`` slipped through as a truthy value and was counted
    as a pass, inflating pass@k on resume; a ``null`` ``task_score`` instead
    broke average-score aggregation only after other tasks had already run.
    Scores outside the grader's 0..1 range could publish impossible averages
    or overflow aggregation, so validate the range before selecting retries.
    Validate the error marker here too, before its truth value determines
    which trials are retried.
    """
    error = trial.get("error")
    if error is not None and not isinstance(error, str):
        raise ValueError(
            f"{source}: expected string or null 'error' for task {task_id!r}, "
            f"got {type(error).__name__}"
        )
    if "passed" in trial:
        passed = trial["passed"]
        if not isinstance(passed, bool):
            raise ValueError(
                f"{source}: expected boolean 'passed' for task {task_id!r}, "
                f"got {passed!r}"
            )
    if "task_score" in trial:
        score = trial["task_score"]
        if not _is_unit_score(score):
            raise ValueError(
                f"{source}: expected finite numeric 'task_score' between 0 and 1 "
                f"for task {task_id!r}, got {score!r}"
            )


def _normalize_entry(task_id: Any, trial: Any, max_trials: int, source: str) -> dict[str, Any]:
    task_id = _validated_task_id(task_id, source)
    if not isinstance(trial, dict):
        raise ValueError(f"{source}: expected trial mapping for task {task_id!r}")
    trial_num = trial.get("trial")
    if not _is_valid_trial_number(trial_num, max_trials):
        raise ValueError(
            f"{source}: invalid trial number {trial_num!r} for task {task_id!r} "
            f"(expected integer in 1..{max_trials})"
        )
    _validate_recorded_outcome(task_id, trial, source)
    return {
        "task_id": task_id,
        # Keep the decoded object borrowed until retry selection. A discarded
        # failure may contain arbitrary metadata that is valid JSON but too
        # deeply nested for deepcopy, and it will never be published again.
        "trial": trial,
    }


def _copy_retained_entry(entry: dict[str, Any], source: str) -> dict[str, Any]:
    """Copy a trial only after selection, with an actionable input error."""
    trial = entry["trial"]
    try:
        copied_trial = copy.deepcopy(trial)
    except (MemoryError, RecursionError) as exc:
        raise ValueError(
            f"{source}: unable to copy retained trial {trial.get('trial')!r} "
            f"for task {entry['task_id']!r}: {exc}"
        ) from exc
    return {**entry, "trial": copied_trial}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # Duplicate trial records have a defined order. Repeated keys within
    # one object could silently replace the entire checkpoint or a verdict.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate field in JSON object")
    return fields


def _read_json_file(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            return json.load(handle, object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError(
            f"Failed to read {path}: JSON nesting exceeds the decoder limit"
        ) from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to read {path}: {exc}") from exc


def _has_checkpoint(path: Path) -> bool:
    """Only an absent directory entry permits fallback to older results."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f"Cannot inspect checkpoint {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        try:
            info = path.stat()
        except OSError as exc:
            raise ValueError(f"Cannot resolve checkpoint {path}: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path}: expected a regular checkpoint file")
    return True


def _read_optional_json(path: Path) -> Any:
    """Read a companion JSON file, returning None when it is unusable.

    Companion files (legacy summaries, search notes and session maps) are
    advisory. A missing, unreadable or truncated companion must never block
    recovery from the authoritative checkpoint or results file.
    """
    try:
        if not path.is_file():
            return None
        return _read_json_file(path)
    except (OSError, ValueError, RecursionError):
        return None


def _search_warning(item: Mapping[str, Any], source: Path) -> bool:
    flag = item["web_real_warned"]
    if flag is not True and flag is not False:
        raise ValueError(f"{source}: expected boolean web_real_warned for task {item['task_id']!r}")
    return flag


def _warned_trials(results: Any) -> dict[str, list]:
    """Legacy results only record the search warning at task granularity."""
    if not isinstance(results, list):
        return {}
    return {
        task["task_id"]: task["trials"]
        for task in results
        if isinstance(task, dict)
        and isinstance(task.get("task_id"), str)
        and isinstance(task.get("trials"), list)
        and isinstance(task.get("task_note"), list)
        and SEARCH_WARNING in task["task_note"]
    }


def _recorded_path(value: str) -> PurePath:
    """Read an absolute path using the checkpoint writer's path rules."""
    return PurePosixPath(value) if value.startswith("/") else PureWindowsPath(value)


def _relocate_evidence(
    root: Path, recorded_dir: Any, entries: list[dict[str, Any]]
) -> None:
    """Keep retained evidence local when the entire batch directory moves."""
    if recorded_dir is None:
        # Older checkpoints and legacy results only record the root in the map.
        session_map = _read_optional_json(root / "session_map.json")
        if isinstance(session_map, dict):
            recorded_dir = session_map.get("trace_dir")
    if not isinstance(recorded_dir, str):
        return
    previous = _recorded_path(recorded_dir)
    current = root.absolute()
    if not previous.is_absolute() or previous == current:
        return

    for entry in entries:
        trial = entry["trial"]
        # Match the writer's exact layout. A basename alone can also match
        # an external trace, and session_origin_file records provenance.
        for field, folder in (("trace_file", ""), ("session_archive_file", "sessions")):
            value = trial.get(field)
            if not isinstance(value, str):
                continue
            source = _recorded_path(value)
            if source.parent != previous / folder:
                continue
            # A POSIX filename may become a subpath or an alias on Windows.
            name = source.name
            if Path(name).name != name or (
                os.name == "nt" and (":" in name or name.endswith((" ", ".")))
            ):
                continue
            local = current / folder / name
            try:
                if local.is_file():
                    trial[field] = str(local)
            except OSError:
                # A valid name on the old filesystem may exceed local limits.
                continue


def _evidence_identities(root: str, link: str, prefix: str) -> Iterator[PurePath | tuple[int, int]]:
    """Compare map paths and, for local evidence, the underlying files."""
    recorded = _recorded_path(link)
    path = recorded if recorded.is_absolute() else Path(link)
    yield path

    # Only inspect files next to the checkpoint or directly in sessions/.
    # External references and paths from another platform stay path-only.
    if not path.name or path.name == ".." or link != prefix + path.name:
        return
    try:
        info = os.stat(os.path.join(root, link))
    except (OSError, ValueError):
        # Optional evidence may be missing or inaccessible on this host.
        return
    if info.st_ino and stat.S_ISREG(info.st_mode):
        yield info.st_dev, info.st_ino


def load_resume_state(
    resume_dir: str | Path,
    selected_task_ids: list[str],
    trials: int,
    *,
    retry_failed: bool = False,
    task_meta: Mapping[str, Mapping[str, Any]] | None = None,
    judge_model: str | None = None,
    model_id: str | None = None,
    sandbox_image: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[int]]]:
    """Load completed trials from *resume_dir* and compute remaining trials per task.

    Uses legacy ``batch_results.json`` only if ``batch_checkpoint.json`` is absent.
    Raises ``ValueError`` if the directory has no state files, has corrupt JSON,
    has a mismatched ``--trials`` count, or contains recorded tasks omitted by
    *selected_task_ids* (preventing accidental truncation of a broader campaign).
    """
    if not isinstance(trials, int) or isinstance(trials, bool) or trials < 1:
        raise ValueError(f"Invalid --trials value: {trials!r} (expected integer >= 1)")

    if resume_dir is None:
        raise ValueError("--resume-from must be a non-empty directory path")
    resolved_resume_dir = validate_resume_args(resume_dir, False)
    assert resolved_resume_dir is not None
    root = Path(resolved_resume_dir)
    checkpoint_path = root / CHECKPOINT_FILENAME
    results_path = root / "batch_results.json"

    recorded_task_ids: set[str] = set()
    raw_entries: list[dict[str, Any]] = []
    saved_definitions = None
    saved_judge = None
    saved_graders = None
    saved_attachments = None
    saved_grader_files = None
    saved_inputs = None
    saved_services = None
    recorded_dir = None
    legacy_warnings = {}
    if _has_checkpoint(checkpoint_path):
        source_path = checkpoint_path
        data = _read_json_file(checkpoint_path)
        if not isinstance(data, dict):
            raise ValueError(f"{checkpoint_path}: expected JSON object")
        recorded_dir = data.get("trace_dir")
        version = data.get("schema_version")
        if version != CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"{checkpoint_path}: unsupported schema_version {version!r} "
                f"(expected {CHECKPOINT_SCHEMA_VERSION})"
            )
        if "judge_model" in data:
            saved_judge = data["judge_model"]
            if not isinstance(saved_judge, str) or not saved_judge.strip():
                raise ValueError(f"{checkpoint_path}: invalid judge_model")
        saved_trials = data.get("trials_per_task")
        if (
            not isinstance(saved_trials, int)
            or isinstance(saved_trials, bool)
            or saved_trials != trials
        ):
            raise ValueError(
                f"Resume trial count mismatch: {checkpoint_path} recorded "
                f"trials_per_task={saved_trials!r}, requested --trials={trials}"
            )
        # An interrupted chunk may have no entries yet for some selected tasks.
        # Older checkpoints without this field still have their trial records.
        saved_tasks = data.get("selected_tasks", [])
        if not isinstance(saved_tasks, list) or any(
            not isinstance(tid, str) or not tid.strip() for tid in saved_tasks
        ):
            raise ValueError(
                f"{checkpoint_path}: expected 'selected_tasks' to list non-empty task IDs"
            )
        recorded_task_ids.update(saved_tasks)
        if "task_yaml_sha256" in data:
            saved_definitions = data["task_yaml_sha256"]
            if not isinstance(saved_definitions, dict):
                raise ValueError(f"{checkpoint_path}: expected task_yaml_sha256 mapping")

        if "task_grader_sha256" in data:
            saved_graders = data["task_grader_sha256"]
            if not isinstance(saved_graders, dict):
                raise ValueError(
                    f"{checkpoint_path}: expected task_grader_sha256 mapping"
                )

        if "task_sandbox_files_sha256" in data:
            saved_inputs = data["task_sandbox_files_sha256"]
            if not isinstance(saved_inputs, dict):
                raise ValueError(
                    f"{checkpoint_path}: expected task_sandbox_files_sha256 mapping"
                )

        if "task_service_files_sha256" in data:
            saved_services = data["task_service_files_sha256"]
            if not isinstance(saved_services, dict):
                raise ValueError(
                    f"{checkpoint_path}: expected task_service_files_sha256 mapping"
                )

        if "task_grader_files_sha256" in data:
            saved_grader_files = data["task_grader_files_sha256"]
            if not isinstance(saved_grader_files, dict):
                raise ValueError(
                    f"{checkpoint_path}: expected task_grader_files_sha256 mapping"
                )

        if "task_attachment_sha256" in data:
            saved_attachments = data["task_attachment_sha256"]
            if not isinstance(saved_attachments, dict):
                raise ValueError(
                    f"{checkpoint_path}: expected task_attachment_sha256 mapping"
                )

        entries_raw = data.get("entries")
        if not isinstance(entries_raw, list):
            raise ValueError(f"{checkpoint_path}: expected 'entries' list")
        # The writer counts raw entries before deduplication and retry filtering.
        # A missing entry would otherwise schedule a completed trial again.
        if "completed_runs" in data:
            completed = data["completed_runs"]
            if type(completed) is not int or completed != len(entries_raw):
                raise ValueError(
                    f"{checkpoint_path}: expected completed_runs to match the "
                    f"number of entries ({len(entries_raw)}). Restore the original checkpoint."
                )
        for item in entries_raw:
            if not isinstance(item, dict):
                raise ValueError(f"{checkpoint_path}: expected entry mapping in 'entries'")
            entry = _normalize_entry(
                item.get("task_id"), item.get("trial"), trials, str(checkpoint_path)
            )
            _check_selected_task(entry["task_id"], recorded_task_ids)
            if "tool_order_sha256" in item:
                order = item["tool_order_sha256"]
                if not isinstance(order, str) or not order:
                    raise ValueError(f"{checkpoint_path}: invalid tool_order_sha256")
                entry["tool_order_sha256"] = order
            if "user_agent_model" in item:
                model = item["user_agent_model"]
                if not isinstance(model, str) or not model.strip():
                    raise ValueError(f"{checkpoint_path}: invalid user_agent_model")
                entry["user_agent_model"] = model
            if "model_id" in item:
                model = item["model_id"]
                if not isinstance(model, str) or not model.strip():
                    raise ValueError(f"{checkpoint_path}: invalid model_id")
                entry["model_id"] = model
            if "sandbox_image" in item:
                image = item["sandbox_image"]
                if not isinstance(image, str) or not image.strip():
                    raise ValueError(f"{checkpoint_path}: invalid sandbox_image")
                entry["sandbox_image"] = image
            if "judge_model" in item:
                judge = item["judge_model"]
                if not isinstance(judge, str) or not judge.strip():
                    raise ValueError(f"{checkpoint_path}: invalid trial judge_model")
                if saved_judge is not None and judge != saved_judge:
                    raise ValueError(f"{checkpoint_path}: conflicting judge_model")
                entry["judge_model"] = judge
            if "web_real_warned" in item:
                entry["web_real_warned"] = _search_warning(item, checkpoint_path)
            raw_entries.append(entry)
        if any("web_real_warned" not in e for e in raw_entries):
            # Old checkpoints lack notes. A missing or damaged companion must
            # never prevent recovery from the authoritative checkpoint.
            legacy_warnings = _warned_trials(_read_optional_json(results_path))
    elif results_path.is_file():
        source_path = results_path
        summary_path = root / "batch_summary.json"
        # Legacy results are authoritative. A truncated or unreadable summary
        # is only a companion and must not block resuming the recorded trials.
        summary_data = _read_optional_json(summary_path)
        if isinstance(summary_data, dict) and "trials_per_task" in summary_data:
            saved_trials = summary_data["trials_per_task"]
            if (
                not isinstance(saved_trials, int)
                or isinstance(saved_trials, bool)
                or saved_trials != trials
            ):
                raise ValueError(
                    f"Resume trial count mismatch: {summary_path} recorded "
                    f"trials_per_task={saved_trials!r}, requested --trials={trials}"
                )
        data = _read_json_file(results_path)
        if not isinstance(data, list):
            raise ValueError(f"{results_path}: expected JSON array of task results")
        legacy_warnings = _warned_trials(data)
        for task_item in data:
            if not isinstance(task_item, dict):
                raise ValueError(f"{results_path}: expected task result mapping")
            tid = task_item.get("task_id")
            trial_list = task_item.get("trials")
            if not isinstance(trial_list, list):
                raise ValueError(f"{results_path}: expected 'trials' list for task {tid!r}")
            if not trial_list:
                # A worker can fail before producing its first numbered trial.
                recorded_task_ids.add(_validated_task_id(tid, str(results_path)))
            for trial_obj in trial_list:
                raw_entries.append(
                    _normalize_entry(tid, trial_obj, trials, str(results_path))
                )
    else:
        raise ValueError(
            f"No {CHECKPOINT_FILENAME} or batch_results.json found in {resume_dir}"
        )

    recorded_task_ids.update(entry["task_id"] for entry in raw_entries)
    extra_task_ids = sorted(recorded_task_ids.difference(selected_task_ids))
    if extra_task_ids:
        raise ValueError(
            "Resume task selection omits previously recorded task(s): "
            f"{', '.join(extra_task_ids)}. Use the original task selection "
            "or start a new trace directory."
        )

    # Deduplicate by (task_id, trial_num), letting the latest entry win.
    latest_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for entry in raw_entries:
        key = (entry["task_id"], entry["trial"]["trial"])
        latest_by_key[key] = entry

    retained_entries: list[dict[str, Any]] = []
    retained_keys: set[tuple[str, int]] = set()
    for key, entry in latest_by_key.items():
        if retry_failed and entry["trial"].get("error"):
            continue
        # A failing grade still came from the judge. An execution error
        # has no grade to protect, even when retained on ordinary resume.
        # An explicit None distinguishes an unidentified legacy grade from
        # a new result that should inherit the current judge when saved.
        if not entry["trial"].get("error"):
            entry.setdefault("judge_model", saved_judge)
        if (
            judge_model is not None
            and entry.get("judge_model") is not None
            and entry["judge_model"] != judge_model
            and not entry["trial"].get("error")
        ):
            raise ValueError(
                f"Judge model mismatch for {key[0]} trial {key[1]}. "
                "Restore the original judge model or start a new trace directory."
            )
        if (
            model_id is not None
            and "model_id" in entry
            and not entry["trial"].get("error")
            and entry["model_id"] != model_id
        ):
            raise ValueError(
                f"Model mismatch for {key[0]} trial {key[1]}. "
                "Restore the original model or start a new trace directory."
            )
        if (
            sandbox_image is not None
            and "sandbox_image" in entry
            and not entry["trial"].get("error")
            and entry["sandbox_image"] != sandbox_image
        ):
            raise ValueError(
                f"Sandbox image mismatch for {key[0]} trial {key[1]}. "
                "Restore the original --sandbox-image or start a new trace directory."
            )
        # Only retained evidence needs to match. A task with no completed
        # trials, or only discarded errors, can start with a new definition.
        tid = key[0]
        if task_meta is not None and saved_definitions is not None:
            current = task_meta[tid]["task_yaml_sha256"]
            if saved_definitions.get(tid) != current:
                raise ValueError(
                    f"Task definition mismatch for {tid}. Restore the original "
                    "task.yaml or start a new trace directory."
                )
        if task_meta is not None and not entry["trial"].get("error"):
            # A retained grade without a recorded order must not inherit
            # today's parameter order when another trial is checkpointed.
            current_order = task_meta[tid].get("tool_order_sha256")
            if current_order is not None or "tool_order_sha256" in entry:
                saved_order = entry.setdefault("tool_order_sha256", None)
                if saved_order is not None and saved_order != current_order:
                    raise ValueError(
                        f"Tool parameter order mismatch for {tid}. Restore the "
                        "original field order or start a new trace directory."
                    )
            inputs = task_meta[tid].get("task_sandbox_files_sha256", [])
            # A legacy grade cannot acquire today's input digests on resume.
            if saved_inputs is None and inputs:
                raise ValueError(
                    f"Missing sandbox input digests for {tid}. Start a new batch."
                )
            if saved_inputs is not None and saved_inputs.get(tid) != inputs:
                raise ValueError(
                    f"Sandbox input mismatch for {tid}. Restore the original "
                    "files or start a new trace directory."
                )
            services = task_meta[tid].get("task_service_files_sha256", [])
            if saved_services is None and services:
                raise ValueError(
                    f"Missing service input digests for {tid}. Start a new batch."
                )
            if saved_services is not None and saved_services.get(tid) != services:
                raise ValueError(
                    f"Service input mismatch for {tid}. Restore the original "
                    "files or start a new trace directory."
                )
        if task_meta is not None:
            references = task_meta[tid].get("task_grader_files_sha256", [])
            if saved_grader_files is None:
                # Never stamp today's references onto an unverified grade.
                if references and not entry["trial"].get("error"):
                    raise ValueError(
                        f"Missing grader file digests for {tid}. "
                        "Start a new batch to grade with the current files."
                    )
            elif saved_grader_files.get(tid) != references:
                raise ValueError(
                    f"Grader file mismatch for {tid}. Restore the original "
                    "files or start a new trace directory."
                )
        if task_meta is not None and saved_attachments is not None:
            current_files = task_meta[tid].get("task_attachment_sha256", [])
            if saved_attachments.get(tid) != current_files:
                raise ValueError(
                    f"Prompt attachment mismatch for {tid}. Restore the original "
                    "files or start a new trace directory."
                )
        if task_meta is not None and saved_graders is not None:
            digest = task_meta[tid].get("task_grader_sha256")
            if tid not in saved_graders or saved_graders[tid] != digest:
                raise ValueError(
                    f"Grader mismatch for {tid}. Restore the original grader.py "
                    "or start a new trace directory."
                )
        if (
            task_meta is not None
            and "user_agent_model" in entry
            and not entry["trial"].get("error")
            and entry["user_agent_model"] != task_meta[tid].get("user_agent_model")
        ):
            raise ValueError(
                f"UserAgent model mismatch for {tid} trial {key[1]}. "
                "Restore the original simulator or start a new trace directory."
            )
        if "web_real_warned" not in entry:
            # Do not borrow a warning from a different revision of the trial.
            entry["web_real_warned"] = entry["trial"] in legacy_warnings.get(key[0], [])
        retained_entries.append(_copy_retained_entry(entry, str(source_path)))
        retained_keys.add(key)

    pending_trials_by_task: dict[str, list[int]] = {}
    for tid in selected_task_ids:
        pending_trials_by_task[tid] = [
            trial_num
            for trial_num in range(1, trials + 1)
            if (tid, trial_num) not in retained_keys
        ]

    _relocate_evidence(root, recorded_dir, retained_entries)
    # Relocating a batch can collapse two recorded paths onto one file.
    owners: dict[PurePath | tuple[int, int], tuple[str, int]] = {}
    trace_root = os.path.join(os.path.abspath(root), "")
    for entry in retained_entries:
        trial = entry["trial"]
        if trial.get("error"):
            continue
        owner = (entry["task_id"], trial["trial"])
        for field, prefix in (("trace_file", ""), ("session_archive_file", "sessions/")):
            value = trial.get(field)
            if not isinstance(value, str) or not value:
                continue
            link = _session_map_path(value, trace_root)
            for identity in _evidence_identities(trace_root, link, prefix):
                previous = owners.setdefault(identity, owner)
                if previous != owner:
                    raise ValueError(
                        f"{source_path}: {field} {link!r} is shared by "
                        f"{previous!r} and {owner!r}. Restore the original trials."
                    )
    return retained_entries, pending_trials_by_task


@dataclass(frozen=True)
class TaskScore:
    """Keep summary inputs separate from the public batch_results.json row."""

    result: dict[str, Any]
    passes: int
    mean: float | None
    has_errors: bool


def aggregate_trials(
    entries: Iterable[dict[str, Any]],
    *,
    task_meta: Mapping[str, Mapping[str, Any]],
    pass_at_k_fn: Callable[[int, int, int], float] = pass_at_k,
) -> dict[str, TaskScore]:
    """Group in first-seen order. Only the lists are new; trials are read-only."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(entry["task_id"], []).append(entry["trial"])

    scores = {}
    for tid, trials in grouped.items():
        # Reports label trials by position, independent of grader completion order.
        trials.sort(key=lambda t: t.get("trial", 0))
        n = len(trials)
        valid = [t for t in trials if not t.get("error")]
        for trial in valid:
            score = trial.get("task_score", 0.0)
            if not _is_unit_score(score):
                raise ValueError(
                    f"task {tid!r}, trial {trial.get('trial')}: expected finite "
                    f"numeric 'task_score' between 0 and 1, got {score!r}"
                )
        c = sum(1 for t in valid if t.get("passed"))
        # The batch mean uses raw scores, while the pass cutoff uses the published value.
        # Ordinary sum can put the same trials on opposite sides of a
        # rounding boundary depending on trial order and Python version.
        mean = (
            math.fsum(t.get("task_score", 0.0) for t in valid) / len(valid)
            if valid
            else None
        )
        avg_score = round(mean, 4) if mean is not None else 0.0
        meta = task_meta.get(tid, {})
        result = {
            "task_id": tid,
            "task_name": meta.get("task_name", ""),
            "difficulty": meta.get("difficulty", ""),
            "trials": trials,
            "error": None if valid else trials[0]["error"],
            "avg_score": avg_score,
            "pass_at_1": pass_at_k_fn(n, c, 1),
            "pass_hat_k": (c / n) ** n,
            "avg_passed": avg_score >= 0.75,
        }
        scores[tid] = TaskScore(result, passes=c, mean=mean, has_errors=len(valid) < n)
    return scores


def _session_map_path(value: str | None, root: str) -> str:
    if not value:
        return ""
    # Each incremental checkpoint rewrites all local links. The trailing
    # separator on root prevents matching a sibling with the same prefix.
    normalized = os.path.normpath(value)
    if normalized.startswith(root):
        return normalized[len(root) :].replace(os.sep, "/")

    # A foreign root, drive or share cannot be made relative to this batch.
    path = _recorded_path(value)
    if path.is_absolute() and not path.is_relative_to(Path(root).anchor):
        return value
    try:
        relative = os.path.relpath(value, root)
    except ValueError:
        # A drive-relative Windows path can also refer to another volume.
        return value
    return relative.replace(os.sep, "/")


def _build_session_map(entries: list[dict[str, Any]], trace_dir: str) -> dict[str, Any]:
    root = os.path.join(os.path.abspath(trace_dir), "")
    session_entries: list[dict[str, Any]] = []
    for entry in entries:
        tid = entry["task_id"]
        t = entry["trial"]
        trace_path = t.get("trace_file")
        archive_path = t.get("session_archive_file")
        if not trace_path and not archive_path:
            continue
        session_entries.append({
            "task_id": tid,
            "trial": t.get("trial"),
            "session_id": t.get("session_id", ""),
            "trace_file": _session_map_path(trace_path, root),
            "session_file": _session_map_path(archive_path, root),
            "original_session_path": t.get("session_origin_file") or "",
        })

    return {
        "trace_dir": trace_dir,
        "sessions_dir": "sessions",
        "entries": session_entries,
    }


def write_batch_checkpoint(
    trace_dir: str | Path,
    batch_results: list[dict[str, Any]],
    *,
    task_meta: Mapping[str, Mapping[str, Any]],
    trials_per_task: int,
    chunk_size: int,
    n_chunks: int,
    judge_model: str | None = None,
    web_real_warned_tasks: Iterable[str] = (),
    pass_at_k_fn: Callable[[int, int, int], float] | None = None,
    final_results: list[dict[str, Any]] | None = None,
) -> str:
    """Publish each file atomically, using final scores when already computed."""
    trace_dir_str = str(trace_dir)
    # Retained entries already carry their original flag, including False.
    # Only newly run trials inherit the current preflight result.
    warned = set(web_real_warned_tasks)
    snapshot = [
        {
            "task_id": item["task_id"],
            "trial": copy.deepcopy(item["trial"]),
            "judge_model": item.get("judge_model", judge_model),
            "tool_order_sha256": item.get(
                "tool_order_sha256",
                task_meta.get(item["task_id"], {}).get("tool_order_sha256"),
            ),
            # Retained legacy grades have no known simulator. Never infer it
            # from this run, even if another trial of the same task used it.
            **(
                {"user_agent_model": item["user_agent_model"]}
                if "user_agent_model" in item
                else {}
            ),
            # Retained legacy grades have no known model. Never infer it
            # from this run, even if another trial of the same task used it.
            **(
                {"model_id": item["model_id"]}
                if "model_id" in item
                else {}
            ),
            # A retry must not assign its image to an older, unidentified grade.
            **(
                {"sandbox_image": item["sandbox_image"]}
                if "sandbox_image" in item
                else {}
            ),
            "web_real_warned": (
                _search_warning(item, Path(trace_dir) / "batch_checkpoint.json")
                if "web_real_warned" in item
                else item["task_id"] in warned
            ),
        }
        for item in list(batch_results)
    ]

    checkpoint_payload = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "trace_dir": str(Path(trace_dir).absolute()),
        "updated_at": round(time.time(), 3),
        "trials_per_task": trials_per_task,
        "chunk_size": chunk_size,
        "n_chunks": n_chunks,
        "selected_tasks": list(task_meta.keys()),
        "completed_runs": len(snapshot),
        "entries": snapshot,
    }
    # Keep the original batch-wide field for homogeneous checkpoints.
    # A mixed retry can identify only its newly graded trials.
    if judge_model is not None and all(
        row["trial"].get("error") or row["judge_model"] == judge_model
        for row in snapshot
    ):
        checkpoint_payload["judge_model"] = judge_model
    for row in snapshot:
        _check_selected_task(row["task_id"], task_meta)
        if row["trial"].get("error") or row["tool_order_sha256"] is None:
            del row["tool_order_sha256"]
        if "judge_model" in checkpoint_payload or row["trial"].get("error") or row["judge_model"] is None:
            del row["judge_model"]
    if task_meta and all("task_yaml_sha256" in meta for meta in task_meta.values()):
        checkpoint_payload["task_yaml_sha256"] = {
            tid: meta["task_yaml_sha256"] for tid, meta in task_meta.items()
        }
        checkpoint_payload["task_grader_sha256"] = {
            tid: meta.get("task_grader_sha256") for tid, meta in task_meta.items()
        }
        checkpoint_payload["task_sandbox_files_sha256"] = {
            tid: meta.get("task_sandbox_files_sha256", [])
            for tid, meta in task_meta.items()
        }
        checkpoint_payload["task_service_files_sha256"] = {
            tid: meta.get("task_service_files_sha256", [])
            for tid, meta in task_meta.items()
        }
        checkpoint_payload["task_grader_files_sha256"] = {
            tid: meta.get("task_grader_files_sha256", [])
            for tid, meta in task_meta.items()
        }
        checkpoint_payload["task_attachment_sha256"] = {
            tid: meta.get("task_attachment_sha256", [])
            for tid, meta in task_meta.items()
        }
    checkpoint_path = Path(trace_dir_str) / CHECKPOINT_FILENAME
    atomic_write_json(checkpoint_path, checkpoint_payload)

    if final_results is None:
        scores = aggregate_trials(
            snapshot, task_meta=task_meta, pass_at_k_fn=pass_at_k_fn or pass_at_k
        )
        final_results = [score.result for score in scores.values()]
    # Build both incremental and final notes from the same retained trials.
    warned_ids = {e["task_id"] for e in snapshot if e["web_real_warned"]}
    results = []
    for task in final_results:
        raw_notes = task.get("task_note")
        notes = [
            note
            for note in (raw_notes if isinstance(raw_notes, list) else [])
            if note != SEARCH_WARNING
        ]
        if task["task_id"] in warned_ids:
            notes.append(SEARCH_WARNING)
        results.append({**task, "task_note": notes})
    atomic_write_json(Path(trace_dir_str) / "batch_results.json", results)
    session_map = _build_session_map(snapshot, trace_dir_str)
    atomic_write_json(Path(trace_dir_str) / "session_map.json", session_map)
    return str(checkpoint_path)
