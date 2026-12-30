#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Compare verified A/B outcomes and measured usage in one collected L4 repeat."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from analyze_runs import hosts

COUNTERS = ("prompt_tokens", "output_tokens", "cache_read_tokens", "requests")
# Count a pair once, at the first failed check across either arm.
UNKNOWN_REASONS = (
    "sweep_unverified",
    "attempt_incomplete",
    "activation_missing",
    "verdict_missing",
)
CHANGES = {
    (True, True): "both_correct",
    (True, False): "regressed",
    (False, True): "improved",
    (False, False): "both_wrong",
}


@dataclass(frozen=True)
class Observation:
    correct: bool | None
    usage: dict[str, int] | None
    reason: str | None = None


def valid_usage(row: object) -> dict[str, int] | None:
    """Prompt includes cache reads, so fresh input is recoverable on older runs."""
    if not isinstance(row, dict):
        return None
    if row.get("aggregate_agrees") is not None and row["aggregate_agrees"] is not True:
        return None
    if not all(type(row.get(k)) is int and row[k] >= 0 for k in COUNTERS):
        return None
    fresh = row["prompt_tokens"] - row["cache_read_tokens"]
    if fresh < 0:
        return None
    if "input_tokens" in row and (
        type(row["input_tokens"]) is not int or row["input_tokens"] != fresh
    ):
        return None
    return {k: row[k] for k in COUNTERS} | {"input_tokens": fresh}


def change(a: Observation | None, b: Observation | None) -> str:
    if a is None or b is None:
        return "unmatched"
    if type(a.correct) is not bool or type(b.correct) is not bool:
        return "unknown"
    return CHANGES[a.correct, b.correct]


def summarize(pairs: list[tuple[Observation | None, Observation | None]]) -> dict:
    """Retain missing outcomes and disputed measurements in their own denominators."""
    counts = {key: 0 for key in (*CHANGES.values(), "unknown", "unmatched")}
    unknown_reasons = dict.fromkeys(UNKNOWN_REASONS, 0)
    groups = {key: [] for key in (*CHANGES.values(), "all_scored")}
    for a, b in pairs:
        label = change(a, b)
        counts[label] += 1
        if a is None or b is None:
            continue
        if label == "unknown":
            reason = next(
                (r for r in UNKNOWN_REASONS if r in (a.reason, b.reason)),
                "verdict_missing",
            )
            unknown_reasons[reason] += 1
            continue
        groups[label].append((a, b))
        groups["all_scored"].append((a, b))
    scored = len(groups["all_scored"])
    both = counts["both_correct"]
    n_a, n_b = both + counts["regressed"], both + counts["improved"]
    result = {
        "selected_union": len(pairs),
        "scored": scored,
        "counts": counts,
        "unknown_reasons": unknown_reasons,
        "a_correct": n_a,
        "b_correct": n_b,
        "a_rate_pct": 100 * n_a / scored if scored else None,
        "b_rate_pct": 100 * n_b / scored if scored else None,
        "delta_pp": 100 * (n_b - n_a) / scored if scored else None,
        "usage": {},
    }
    for key, bucket in groups.items():
        measured = [
            (a.usage, b.usage)
            for a, b in bucket
            if a.usage is not None and b.usage is not None
        ]
        stats = {
            "measured_pairs": len(measured),
            "missing_pairs": len(bucket) - len(measured),
        }
        for metric in (*COUNTERS, "input_tokens"):
            left = sum(x[metric] for x, _ in measured) if measured else None
            right = sum(y[metric] for _, y in measured) if measured else None
            stats[metric] = {
                "a": left,
                "b": right,
                "savings_pct": 100 * (left - right) / left if left else None,
            }
        result["usage"][key] = stats
    return result


def object_from(path: Path) -> dict:
    doc = json.loads(path.read_bytes())
    if not isinstance(doc, dict):
        raise TypeError("expected a JSON object")
    return doc


def optional_object(path: Path) -> dict:
    """An unreadable optional record supplies no evidence."""
    try:
        return object_from(path) if path.is_file() else {}
    except (OSError, ValueError, TypeError, RecursionError):
        return {}


def ids(values: object) -> set[str]:
    if not isinstance(values, list) or not all(
        isinstance(i, str) and i for i in values
    ):
        raise ValueError("invalid instance IDs")
    unique = set(values)
    if len(unique) != len(values):
        raise ValueError("duplicate instance IDs")
    return unique


def optional_ids(values: object) -> set[str]:
    """An absent or null list supplies no verdicts."""
    return set() if values is None else ids(values)


def verified_results(
    arm: Path, evaluation: Path, chosen: set[str], repeat: int, side: str
) -> dict[str, bool]:
    """Require the current predictions digest and an unambiguous per-task verdict."""
    preds = arm / "run" / "preds.json"
    if not preds.is_file():
        # An absent file can also mean an incomplete collection. Only an explicit
        # empty prediction list proves that a completed attempt submitted nothing.
        return {}
    data = preds.read_bytes()
    submissions = json.loads(data)
    if isinstance(submissions, list) and all(
        isinstance(item, dict) for item in submissions
    ):
        submitted = ids([item.get("instance_id") for item in submissions])
    elif isinstance(submissions, dict):
        if any(
            not isinstance(v, dict) or v.get("instance_id", k) != k
            for k, v in submissions.items()
        ):
            raise ValueError("inconsistent prediction IDs")
        submitted = ids(list(submissions))
    else:
        raise ValueError("invalid predictions")
    if not submitted <= chosen:
        raise ValueError("unselected prediction")
    if not submitted:
        return dict.fromkeys(chosen, False)
    marker = evaluation / ".eval-complete"
    if not marker.is_file():
        return {}
    parts = marker.read_text().split()
    if (
        len(parts) != 2
        or parts[0] != hashlib.sha256(data).hexdigest()
        or not re.fullmatch(
            rf"l4r{repeat}{side}-[0-9a-f]{{12}}-{parts[0][:12]}", parts[1]
        )
    ):
        return {}
    matches = list((evaluation / "evaluate").glob(f"*.{parts[1]}.json"))
    if len(matches) != 1:
        return {}
    report = object_from(matches[0])
    count = report.get("submitted_instances")
    if type(count) is not int or count != len(submitted):
        raise ValueError("missing or inconsistent submitted_instances")
    resolved = optional_ids(report.get("resolved_ids"))
    errors = optional_ids(report.get("error_ids"))
    failed = optional_ids(report.get("unresolved_ids")) | optional_ids(
        report.get("empty_patch_ids")
    )
    if (
        (resolved & (failed | errors))
        or not resolved <= submitted
        or not (failed | errors) <= chosen
    ):
        raise ValueError("contradictory or out-of-selection evaluation")
    # A submitted patch missing a verdict is unscored. A completed attempt without
    # a submitted patch, including a timeout, remains a failure in the denominator.
    return {
        k: k in resolved
        for k in chosen - errors
        if k not in submitted or k in resolved | failed
    }


class UnverifiedSweep(ValueError):
    """A fixed exclusion reason safe to include in the aggregate report."""


def sweep_signature(root: Path, repeat: int) -> tuple[str, ...]:
    if not root.is_dir():
        raise UnverifiedSweep("missing_repeat")
    if not any((root / f"arm-{side}").is_dir() for side in ("a", "b")):
        raise UnverifiedSweep("missing_arms")
    path = root / "sweep-summary.txt"
    if not path.is_file():
        raise UnverifiedSweep("missing_sweep_summary")
    text = path.read_text()
    # Restrict this first version to an unambiguous single sweep. Appended partial
    # attempts can mix configs and stale arm outputs even with the same repeat index.
    starts = re.findall(r"sweep repeat=.*", text)
    if len(starts) != 1:
        raise UnverifiedSweep("ambiguous_sweep")
    start = re.match(
        r"sweep repeat=(\d+) arms=([a-z,]+).*?temperature=(\S+)", starts[0]
    )
    aliases = set(re.findall(r"\bmodel_alias=(\S+)", text))
    revisions = set(re.findall(r"\brevision=(\S+)", text))
    if not start or len(aliases) != 1 or len(revisions) != 1 or "unknown" in revisions:
        raise UnverifiedSweep("invalid_sweep_config")
    number, arms, temp = start.groups()
    if (
        number != str(repeat)
        or not {"a", "b"} <= set(arms.split(","))
        or len(arms.split(",")) != len(set(arms.split(",")))
    ):
        raise UnverifiedSweep("invalid_repeat_or_arms")
    if (
        "all arms produced evidence-backed results" not in text
        or "GUARD FAILED" in text
    ):
        raise UnverifiedSweep("incomplete_sweep")
    model = aliases.pop()
    stamps = []
    for phase in ("before", "after"):
        marker = root / f"model-created.{phase}.json"
        if not marker.is_file():
            raise UnverifiedSweep("missing_model_snapshot")
        entries = object_from(marker).get("data")
        if not isinstance(entries, list):
            raise UnverifiedSweep("invalid_model_snapshot")
        values = [
            v.get("created")
            for v in entries
            if isinstance(v, dict) and v.get("id") == model
        ]
        if len(values) != 1 or type(values[0]) is not int:
            raise UnverifiedSweep("invalid_model_snapshot")
        stamps.append(values[0])
    if stamps[0] != stamps[1]:
        raise UnverifiedSweep("snapshot_drift")
    # remote_run.sh writes "unset" when it uses OpenClaw's greedy default.
    return model, str(stamps[0]), revisions.pop(), "0" if temp == "unset" else temp


def activation_evidence(run: Path) -> dict[str, bool]:
    """Only one readable, strong record can establish activation for a task."""
    evidence = {}
    for path in (run / "openclaw-tokenless-evidence").glob("*.json"):
        doc = optional_object(path)
        name = doc.get("instance_id")
        if name is not None and not isinstance(name, str):
            evidence[path.stem] = False
            continue
        name = name or path.stem
        # A second claim invalidates the first regardless of traversal order.
        evidence[name] = name not in evidence and doc.get("strong") is True
    return evidence


def usage_rows(arm: Path, side: str) -> dict[str, object]:
    """Keep usable counters independent of the verified harness verdicts."""
    report = optional_object(arm / "report.json")
    rows = report.get("instances")
    if report.get("arm", side) != side or not isinstance(rows, dict):
        return {}
    totals = report.get("totals")
    if totals is None:
        return rows
    if not isinstance(totals, dict):
        return {}
    disputed = totals.get("instances_with_disagreeing_aggregate")
    if disputed is None:
        return rows
    if not isinstance(disputed, list):
        return {}
    # Repeated exclusions still identify the same disputed row. An invalid
    # ID leaves us unable to tell which counters are safe to use.
    for task in disputed:
        if not isinstance(task, str) or not task:
            return {}
        rows.pop(task, None)
    return rows


def read_side(
    root: Path, repeat: int, side: str, valid: bool
) -> dict[str, Observation]:
    arm = root / "out" / f"repeat-{repeat}" / f"arm-{side}"
    if not arm.is_dir():
        return {}
    source = arm / "selection.json"
    meta = arm / "run" / "run_metadata.json"
    selection = object_from(source) if source.is_file() else object_from(meta)
    chosen = ids(selection.get("instance_ids"))
    if not chosen:
        raise ValueError("empty task selection")
    if not valid:
        return dict.fromkeys(chosen, Observation(None, None, "sweep_unverified"))
    complete = source.is_file() and selection.get("attempt_complete") is True
    status = selection.get("attempt_exit")
    if type(status) is not int or status != 0:
        complete = False
    if meta.is_file():
        metadata = object_from(meta)
        if "instance_ids" in metadata and ids(metadata["instance_ids"]) != chosen:
            complete = False
    if not complete:
        return dict.fromkeys(chosen, Observation(None, None, "attempt_incomplete"))
    results = verified_results(
        arm, root / "eval" / f"repeat-{repeat}-arm-{side}", chosen, repeat, side
    )
    instances = usage_rows(arm, side)
    evidence = activation_evidence(arm / "run") if side == "b" else {}
    readings = {}
    for task in chosen:
        if side == "b" and not evidence.get(task):
            readings[task] = Observation(None, None, "activation_missing")
        else:
            readings[task] = Observation(
                results.get(task), valid_usage(instances.get(task))
            )
    return readings


def analyze(runs: Path, repeat: int) -> dict:
    if repeat < 1:
        raise ValueError("repeat must be positive")
    if not runs.is_dir():
        raise ValueError(f"--runs is not a directory: {runs}")
    slots = hosts(str(runs))
    owners = set()
    signatures = set()
    excluded = []
    pairs = []
    for name in slots.values():
        host = runs / name
        sweep = host / "out" / f"repeat-{repeat}"
        reason = None
        try:
            signatures.add(sweep_signature(sweep, repeat))
        except UnverifiedSweep as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError):
            reason = "unreadable_sweep"
        a = read_side(host, repeat, "a", reason is None)
        b = read_side(host, repeat, "b", reason is None)
        tasks = a.keys() | b.keys()
        if reason is not None:
            excluded.append({"reason": reason, "selected_union": len(tasks)})
        if tasks & owners:
            raise ValueError("overlapping task selections across hosts")
        owners.update(tasks)
        pairs.extend((a.get(t), b.get(t)) for t in sorted(tasks))
    if not signatures:
        reasons = sorted({item["reason"] for item in excluded})
        if reasons == ["missing_repeat"]:
            raise ValueError(f"repeat {repeat} was not collected")
        raise ValueError(f"no verified hosts for repeat {repeat}: {', '.join(reasons)}")
    if len(signatures) > 1:
        raise ValueError("incompatible model/configuration snapshots across hosts")
    return {
        "repeat": repeat,
        "arms": ["a", "b"],
        "metric": "paired SWE-bench verdicts",
        "caveat": (
            "Rates cover only scored pairs on verified hosts. Missing pairs can "
            "depend on B's activation. These rates on a guided corpus are not "
            "comparable to the all-selected rate or published SWE-bench results."
        ),
        "hosts_total": len(slots),
        "hosts_verified": len(slots) - len(excluded),
        "excluded_hosts": excluded,
        **summarize(pairs),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--out", type=Path, help="new JSON file (default: stdout)")
    args = parser.parse_args()
    try:
        text = json.dumps(analyze(args.runs, args.repeat), indent=2, allow_nan=False)
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        raise SystemExit(f"cannot verify run evidence: {exc}") from exc
    if args.out:
        try:
            with args.out.open("x", encoding="utf-8") as stream:
                print(text, file=stream)
        except OSError as exc:
            raise SystemExit(f"cannot write --out: {exc}") from exc
    else:
        print(text)


if __name__ == "__main__":
    main()
