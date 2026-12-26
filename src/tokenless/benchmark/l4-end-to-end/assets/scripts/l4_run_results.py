# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Shared CLI loader. Keep this module beside both L4 analyzer scripts."""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def _result_paths(root: Path, *, strict: bool) -> Iterator[Path]:
    # rglob silently omits unreadable directories. A flat copy could then
    # decide the verdict in place of a conflicting namespaced result.
    def scan_error(error: OSError) -> None:
        if isinstance(error, FileNotFoundError) and error.filename == os.fspath(root):
            return  # An arm may not have produced results yet.
        path = error.filename or root
        raise SystemExit(
            f"cannot scan L4 results at {path}: {error.strerror or error}"
        ) from error

    for directory, _, files in os.walk(root, onerror=scan_error if strict else None):
        for name in fnmatch.filter(files, "*.json"):
            yield Path(directory) / name


def iter_instance_results(
    arm_dir: str | Path, *, strict: bool = True
) -> Iterator[tuple[Path, str, dict[str, Any]]]:
    """Read flat summaries and the SWE writer's paths for namespaced IDs."""
    root = Path(arm_dir) / "run" / "results"
    for path in sorted(_result_paths(root, strict=strict)):
        nested = path.parent != root
        try:
            with path.open(encoding="utf-8") as source:
                document = json.load(source)
        except (OSError, ValueError) as error:
            if not strict or (nested and isinstance(error, ValueError)):
                continue
            raise SystemExit(f"cannot read L4 result {path}: {error}") from error

        instance_id = (
            document.get("instance_id") if isinstance(document, dict) else None
        )
        if not isinstance(instance_id, str) or not instance_id:
            if nested or not strict:
                continue
            raise SystemExit(f"L4 result {path} needs a nonempty instance_id")

        # As in SWE resume, a nested backup is not a result for the ID it
        # contains. Flat files may still use legacy or archive names.
        if nested and path != root / f"{instance_id}.json":
            continue
        yield path, instance_id, document


def load_instance_results(arm_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Keep the first equivalent copy in path order. Exit on invalid inputs."""
    results: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    for path, instance_id, document in iter_instance_results(arm_dir):
        if instance_id in results:
            # Dict equality treats False, 0 and 0.0 as equal, but the run
            # analyzer checks the string form of openclaw_returncode.
            # Compare sorted JSON only for duplicates to retain scalar types.
            first = results[instance_id]
            if json.dumps(first, sort_keys=True) != json.dumps(
                document, sort_keys=True
            ):
                raise SystemExit(
                    f"conflicting L4 results for instance {instance_id!r}: "
                    f"first {paths[instance_id]} and then {path}. "
                    "No report written. Inspect both files and move the extra "
                    "copy out of run/results/ before retrying."
                )
            continue
        results[instance_id] = document
        paths[instance_id] = path
    return results
