# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Shared CLI loader. Keep this module beside both L4 analyzer scripts."""

from __future__ import annotations

import fnmatch
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal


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
    arm_dir: str | Path,
    *,
    mode: Literal["runs", "reproducibility", "preflight"] = "runs",
) -> Iterator[tuple[Path, str, dict[str, Any]]]:
    """Read flat summaries and the SWE writer's paths for namespaced IDs.

    Only preflight tolerates incomplete scans. Reproducibility skips bad
    documents with a warning, but still needs all readable copies to agree.
    """
    preflight = mode == "preflight"
    root = Path(arm_dir) / "run" / "results"
    for path in sorted(_result_paths(root, strict=not preflight)):
        nested = path.parent != root
        try:
            with path.open(encoding="utf-8-sig") as source:
                document = json.load(source)
        except OSError as error:
            if preflight:
                continue
            raise SystemExit(f"cannot read L4 result {path}: {error}") from error
        except (ValueError, RecursionError) as error:
            if nested or preflight:
                continue
            if mode == "reproducibility":
                print(f"skipping unreadable result document: {path}", file=sys.stderr)
                continue
            raise SystemExit(f"cannot read L4 result {path}: {error}") from error

        instance_id = (
            document.get("instance_id") if isinstance(document, dict) else None
        )
        if not isinstance(instance_id, str) or not instance_id:
            if nested or preflight:
                continue
            if mode == "reproducibility":
                reason = (
                    "result document without string instance_id"
                    if isinstance(document, dict)
                    else "unreadable result document"
                )
                print(f"skipping {reason}: {path}", file=sys.stderr)
                continue
            raise SystemExit(f"L4 result {path} needs a nonempty instance_id")

        # As in SWE resume, a nested backup is not a result for the ID it
        # contains. Flat files may still use legacy or archive names.
        if nested and path != root / f"{instance_id}.json":
            continue
        yield path, instance_id, document


def _same_json_value(left: Any, right: Any) -> bool:
    # Python equates False, 0 and 0.0. Comparing serialized values instead
    # would incorrectly distinguish the two signs of floating-point zero.
    # For return codes, ok_instance() rejects both "0.0" and "-0.0".
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if a is b:
            continue
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((value, b[key]) for key, value in a.items())
        elif isinstance(a, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b))
        elif a != b:
            return False
    return True


def _first_difference(first: dict[str, Any], other: dict[str, Any]) -> str | None:
    for key in sorted(first.keys() | other.keys()):
        if key not in first or key not in other:
            return key
        if not _same_json_value(first[key], other[key]):
            return key
    return None


def load_instance_results(
    arm_dir: str | Path, *, mode: Literal["runs", "reproducibility"] = "runs"
) -> dict[str, dict[str, Any]]:
    """Keep the first equivalent copy in path order. Exit on conflicts."""
    results: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    for path, instance_id, document in iter_instance_results(arm_dir, mode=mode):
        if instance_id in results:
            field = _first_difference(results[instance_id], document)
            if field is not None:
                raise SystemExit(
                    f"conflicting L4 results for instance {instance_id!r}: "
                    f"field {field!r} differs between {paths[instance_id]} "
                    f"and {path}. "
                    "No report written. Inspect both files and move the extra "
                    "copy out of run/results/ before retrying."
                )
            continue
        results[instance_id] = document
        paths[instance_id] = path
    return results
