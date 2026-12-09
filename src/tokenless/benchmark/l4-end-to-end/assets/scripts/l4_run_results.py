# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Read the measured instance results belonging to one L4 run cell."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_instance_results(arm_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Read one result per instance and flag conflicting copies by path."""
    results: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    for path in sorted((Path(arm_dir) / "run" / "results").glob("*.json")):
        try:
            with path.open(encoding="utf-8") as source:
                document = json.load(source)
        except (OSError, ValueError) as error:
            raise SystemExit(f"cannot read L4 result {path}: {error}") from error

        instance_id = (
            document.get("instance_id") if isinstance(document, dict) else None
        )
        if not isinstance(instance_id, str) or not instance_id:
            raise SystemExit(f"L4 result {path} needs a nonempty instance_id")

        if instance_id in results:
            if document != results[instance_id]:
                raise SystemExit(
                    f"conflicting L4 results for instance {instance_id!r}: "
                    f"{paths[instance_id]} and {path}"
                )
            continue
        results[instance_id] = document
        paths[instance_id] = path
    return results
