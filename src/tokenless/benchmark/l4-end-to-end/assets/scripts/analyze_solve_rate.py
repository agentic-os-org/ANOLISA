#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Aggregate SWE-bench evaluation reports into the solve rate the L4 report cites.

Solve rate is the only end-to-end correctness metric here: an instance is resolved
only when its FAIL_TO_PASS tests go from failing to passing and its PASS_TO_PASS
tests stay passing. Everything else in the report -- tokens, requests, wall-clock --
is economics, and economics without correctness cannot say whether an arm is better.

Emits per-arm rates pooled over hosts for each repeat, plus the instances that
failed. A failure list matters more than the rate on this corpus: the prompts hand
over the answer (see audit_prompt_disclosure.py), so an unresolved instance is
usually a mechanical defect rather than a hard task, and one that recurs across
repeats and arms is a reproducible defect rather than run-to-run noise.
"""

from __future__ import annotations

import argparse
import collections
import glob
import hashlib
import json
import os
import re
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
L4 = os.path.normpath(os.path.join(HERE, "..", ".."))


_DUPLICATE = object()


def _report_object(pairs):
    # The default decoder keeps only the last value. Mark repeats so only
    # fields consumed by this analyzer can invalidate the report.
    fields = {}
    for name, value in pairs:
        fields[name] = _DUPLICATE if name in fields else value
    return fields


def _report_field(doc, field, path):
    value = doc.get(field)
    if value is _DUPLICATE:
        raise ValueError(f"invalid {field} in {path} (duplicate field)")
    return value


def _verdict_ids(doc, field, path, selected):
    values = _report_field(doc, field, path)
    if not isinstance(values, list) or not all(
        isinstance(iid, str) and iid for iid in values
    ):
        raise ValueError(
            f"invalid {field} in {path} (expected an array of nonempty task IDs)"
        )
    ids = set(values)
    if len(ids) != len(values):
        raise ValueError(f"invalid {field} in {path} (duplicate task IDs)")
    if selected is not None and not ids <= selected:
        raise ValueError(
            f"invalid {field} in {path} "
            f"(IDs outside the selected task set: {sorted(ids - selected)})"
        )
    return ids


def _instance_count(doc, field, path, graded):
    if field not in doc:
        return None
    count = _report_field(doc, field, path)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError(f"invalid {field} in {path} (expected a nonnegative integer)")
    if count < graded:
        raise ValueError(
            f"invalid {field} in {path} (fewer than {graded} graded tasks)"
        )
    return count


def _validated_outcomes(doc, path, selected, *, coverage_only=False):
    """Validate supplied verdicts and counts before reuse or publication."""
    outcomes = {}
    for field in ("resolved_ids", "unresolved_ids", "empty_patch_ids", "error_ids"):
        # Grading also accepts abbreviated reports with only the verdicts
        # present. The score publisher still needs an explicit resolution list.
        if field not in doc and (coverage_only or field != "resolved_ids"):
            outcomes[field] = set()
        elif coverage_only and field != "resolved_ids" and doc[field] is None:
            outcomes[field] = set()
        else:
            outcomes[field] = _verdict_ids(doc, field, path, selected)

    resolved = outcomes["resolved_ids"]
    # Deriving failures from the selection would hide conflicting verdicts.
    for field in ("error_ids", "empty_patch_ids", "unresolved_ids"):
        if overlap := resolved & outcomes[field]:
            raise ValueError(
                f"conflicting resolved_ids and {field} in {path}: {min(overlap)!r}"
            )
    # Check each host before pooling. Only explicit verdicts count here:
    # the derived failure list also includes tasks that never ran.
    graded = len(resolved) + len(outcomes["unresolved_ids"])
    submitted = _instance_count(doc, "submitted_instances", path, graded)
    # A submission from another host or repeat cannot back this resolution.
    if resolved and submitted is None and not coverage_only:
        raise ValueError(f"missing submitted_instances in {path}")
    completed = _instance_count(doc, "completed_instances", path, graded)
    if completed is not None and submitted is not None and completed > submitted:
        raise ValueError(f"completed_instances exceeds submitted_instances in {path}")
    return outcomes, submitted, completed


def valid_end_time(value: object) -> bool:
    # Keep in sync with reportgen/l4.py. Check the hour and offset
    # before fromisoformat normalizes 24:00 (Python 3.14+) or offset minutes.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ](?:[01][0-9]|2[0-3]):[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?",
        value,
    ):
        return False
    try:
        # Only the calendar and clock need parsing. This also works before
        # Python 3.11, which rejects Z and some fractional precisions.
        datetime.fromisoformat(value[:19])
    except ValueError:
        return False
    return True


def selected_tasks(run_dir):
    finished = None
    for path in (
        os.path.join(os.path.dirname(run_dir), "selection.json"),
        os.path.join(run_dir, "run_metadata.json"),
    ):
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as selection_file:
                    evidence = json.load(selection_file)
            except (OSError, ValueError, RecursionError) as error:
                print(
                    f"Warning: skipping unreadable selection document {path}: "
                    f"{type(error).__name__}: {error}",
                    file=sys.stderr,
                )
                continue
            if not isinstance(evidence, dict):
                print(
                    f"Warning: skipping non-object selection document: {path}",
                    file=sys.stderr,
                )
                continue
            if finished is None:
                # The sweep's selection describes its current attempt. Only fall
                # back to the runner's end time in a metadata-only collection.
                finished = (
                    evidence.get("attempt_complete") is True
                    if os.path.basename(path) == "selection.json"
                    else valid_end_time(evidence.get("ended_at"))
                )
            ids = evidence.get("instance_ids")
            if (
                isinstance(ids, list)
                and ids
                and all(isinstance(iid, str) and iid for iid in ids)
            ):
                return set(ids), finished
    return None, False


def submitted_task_ids(run_dir):
    preds_path = os.path.join(run_dir, "preds.json")
    if not os.path.isfile(preds_path):
        return None
    try:
        with open(preds_path, encoding="utf-8") as predictions:
            preds = json.load(predictions)
    except (OSError, ValueError, RecursionError) as error:
        print(
            f"Warning: skipping unreadable predictions document {preds_path}: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return None
    if isinstance(preds, dict):
        ids = set()
        for key, value in preds.items():
            if (
                isinstance(value, dict)
                and isinstance(value.get("instance_id"), str)
                and value["instance_id"]
            ):
                ids.add(value["instance_id"])
            elif isinstance(key, str) and key:
                ids.add(key)
        return ids
    if isinstance(preds, list):
        return {
            item["instance_id"]
            for item in preds
            if isinstance(item, dict)
            and isinstance(item.get("instance_id"), str)
            and item["instance_id"]
        }
    print(
        f"Warning: skipping predictions document with unsupported shape: {preds_path}",
        file=sys.stderr,
    )
    return None


def unscored_submissions(selected, submitted, error, verdicted):
    """Unsubmitted timeouts remain model failures, not missing harness verdicts."""
    if selected is None or submitted is None:
        return set(error)
    expected = submitted & selected
    return (error & expected) | (expected - verdicted)


def evaluation_complete(run_dir, cell_root, run_id):
    """Check only the report bound to the current prediction marker."""
    directory = os.path.join(cell_root, "evaluate")
    try:
        reports = [
            name for name in os.listdir(directory) if name.endswith(f".{run_id}.json")
        ]
        if len(reports) != 1:
            return False
        path = os.path.join(directory, reports[0])
        with open(path, encoding="utf-8") as report:
            doc = json.load(report, object_pairs_hook=_report_object)
        selected, _ = selected_tasks(run_dir)
        submitted = submitted_task_ids(run_dir)
        if selected is None or submitted is None or not isinstance(doc, dict):
            return False
        outcomes, _, _ = _validated_outcomes(doc, path, selected, coverage_only=True)
    except (OSError, ValueError, RecursionError):
        return False
    verdicted = (
        outcomes["resolved_ids"]
        | outcomes["unresolved_ids"]
        | outcomes["empty_patch_ids"]
    )
    return not unscored_submissions(
        selected, submitted, outcomes["error_ids"], verdicted
    )


def unscored_cells(evals, runs, seen_runs):
    """保留没有评分报告的选定任务；尚未完成的尝试不能发布解决率。"""
    roots = {runs or evals}
    if runs is None and os.path.basename(os.path.normpath(evals)) == "eval":
        roots.add(os.path.dirname(os.path.normpath(evals)))
    arms = set()
    for root in roots:
        arms.update(
            glob.glob(
                f"{glob.escape(root)}/**/out/repeat-*/arm-*",
                recursive=True,
            )
        )
    for arm_dir in sorted(arms):
        run_dir = os.path.join(arm_dir, "run")
        if os.path.abspath(run_dir) in seen_runs:
            continue
        if not (
            os.path.isfile(os.path.join(arm_dir, "selection.json"))
            or os.path.isfile(os.path.join(run_dir, "run_metadata.json"))
        ):
            continue
        match = re.fullmatch(
            r"repeat-(\d+)", os.path.basename(os.path.dirname(arm_dir))
        )
        arm_match = re.fullmatch(r"arm-([a-z])", os.path.basename(arm_dir))
        if not match or not arm_match:
            continue
        selected, finished = selected_tasks(run_dir)
        if selected is None:
            raise SystemExit(f"selected task denominator is missing: {arm_dir}")
        preds_path = os.path.join(run_dir, "preds.json")
        submitted = 0
        if os.path.isfile(preds_path):
            try:
                with open(preds_path, encoding="utf-8") as predictions:
                    preds = json.load(predictions)
            except (OSError, ValueError, RecursionError):
                raise SystemExit(f"invalid predictions document: {preds_path}") from None
            if not isinstance(preds, (dict, list)):
                raise SystemExit(f"invalid predictions document: {preds_path}")
            submitted = len(preds)
        no_predictions = finished and submitted == 0
        host_dir = os.path.dirname(os.path.dirname(os.path.dirname(arm_dir)))
        yield {
            "_source": arm_dir,
            "host": os.path.basename(host_dir),
            "repeat": int(match.group(1)),
            "arm": arm_match.group(1),
            "selected": len(selected),
            "submitted": submitted,
            "completed": 0,
            "resolved": [],
            "unresolved": sorted(selected) if no_predictions else [],
            "unscored": [] if no_predictions else sorted(selected),
            "empty_patch": [],
            "error": [],
            "evaluation_status": "no_predictions" if no_predictions else "unscored",
            "prediction_verification": "not_applicable"
            if no_predictions
            else "unverified",
        }


def load_reports(evals: str, runs: str | None = None, allow_legacy: bool = False):
    """Read every per-arm SWE-bench report under a collected eval tree.

    Layout: ``<evals>/<host>/repeat-<n>-arm-<x>/evaluate/<model>.<run-id>.json``.
    Only exact cell names count. Warn and skip suffixed copies such as
    repeat-1-arm-a.backup so they cannot complete a pending evaluation.
    The nested ``logs/`` copies are skipped: they are per-instance, not per-arm.

    The CLI requires a denominator before checking verdicts. Other callers
    can inspect submitted counts from legacy reports without scoring them.

    Per-cell ``evaluation_status`` values:
    - ``"scored"``: SHA-bound report covers all submitted selected tasks.
    - ``"incomplete"``: SHA-bound report exists, but submitted tasks lack verdicts.
    - ``"unscored"``: no current evaluation report yet (or attempt unfinished).
    - ``"no_predictions"``: finished attempt with zero submitted predictions.
    """
    return _collect_reports(evals, runs, allow_legacy, require_selection=False)


def _collect_reports(
    evals: str, runs: str | None, allow_legacy: bool, *, require_selection: bool
):
    out = []
    seen_runs = set()
    for path in sorted(
        glob.glob(
            f"{glob.escape(evals)}/**/repeat-*-arm-*/evaluate/*.json",
            recursive=True,
        )
    ):
        if f"{os.sep}logs{os.sep}" in path:
            continue
        cell_root = os.path.dirname(os.path.dirname(path))
        marker_path = os.path.join(cell_root, ".eval-complete")
        m = re.fullmatch(r"repeat-(\d+)-arm-([a-z])", os.path.basename(cell_root))
        if not m:
            print(f"skipping noncanonical evaluation: {cell_root}", file=sys.stderr)
            continue
        marker = ""
        if os.path.exists(marker_path):
            with open(marker_path, encoding="utf-8") as marker_file:
                marker = marker_file.read().strip()
        if marker == "pending":
            continue
        run_root = os.path.dirname(os.path.dirname(cell_root))
        if runs is not None:
            host_dir = os.path.dirname(os.path.relpath(cell_root, evals))
            if os.path.basename(host_dir) == "eval":
                host_dir = os.path.dirname(host_dir)
            run_root = os.path.join(runs, host_dir)
        run_dir = os.path.join(
            run_root, "out", f"repeat-{m.group(1)}", f"arm-{m.group(2)}", "run"
        )
        verified = False
        if marker:
            completed = marker.split()
            if len(completed) != 2 or not re.fullmatch(r"[0-9a-f]{64}", completed[0]):
                raise SystemExit(f"invalid evaluation completion marker: {marker_path}")
            if not os.path.basename(path).endswith(f".{completed[1]}.json"):
                continue
            preds_path = os.path.join(run_dir, "preds.json")
            if os.path.isfile(preds_path):
                with open(preds_path, "rb") as predictions:
                    digest = hashlib.sha256(predictions.read()).hexdigest()
                if digest != completed[0]:
                    continue
                verified = True
        if not verified and not allow_legacy:
            raise SystemExit(
                f"cannot bind evaluation to current predictions: {path}; supply --runs, "
                "or --allow-legacy for explicitly unverified historical reports"
            )
        host_dir = os.path.dirname(cell_root)
        if os.path.basename(host_dir) == "eval":
            host_dir = os.path.dirname(host_dir)
        try:
            with open(path, encoding="utf-8") as report:
                doc = json.load(report, object_pairs_hook=_report_object)
        except (OSError, ValueError, RecursionError) as error:
            # A verified report is current. Skipping it could replace an
            # existing score while the report is still being copied.
            if verified:
                raise SystemExit(
                    f"cannot read evaluation report {path}: {error}"
                ) from None
            print(
                f"Warning: skipping unreadable evaluation report {path}: "
                f"{type(error).__name__}: {error}",
                file=sys.stderr,
            )
            continue
        if not isinstance(doc, dict):
            if verified:
                raise SystemExit(f"invalid evaluation report object: {path}")
            print(
                f"Warning: skipping non-object evaluation report: {path}",
                file=sys.stderr,
            )
            continue
        selected, _ = selected_tasks(run_dir)
        if selected is None:
            if not allow_legacy:
                raise SystemExit(f"selected task denominator is missing: {run_dir}")
            if require_selection:
                raise SystemExit(
                    f"legacy evaluation has no selected-task denominator: {path}"
                )
        try:
            outcomes, submitted, completed = _validated_outcomes(doc, path, selected)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        resolved = outcomes["resolved_ids"]
        reported_unresolved = outcomes["unresolved_ids"]
        empty_patch = outcomes["empty_patch_ids"]
        error = outcomes["error_ids"]
        unscored = unscored_submissions(
            selected,
            submitted_task_ids(run_dir) if selected is not None else None,
            error,
            resolved | reported_unresolved | empty_patch,
        )
        unresolved = (
            selected - resolved - unscored
            if selected is not None
            else reported_unresolved - unscored
        )
        run_key = os.path.abspath(run_dir)
        if run_key in seen_runs:
            raise SystemExit(
                f"duplicate current evaluation report for one cell: {path}"
            )
        seen_runs.add(run_key)
        out.append(
            {
                "_source": cell_root,
                "host": os.path.basename(host_dir),
                "evaluation_status": "incomplete" if unscored else "scored",
                "unscored": sorted(unscored),
                "selected": len(selected) if selected is not None else None,
                "prediction_verification": "current"
                if verified
                else "legacy_unverified",
                "repeat": int(m.group(1)),
                "arm": m.group(2),
                "submitted": submitted,
                "completed": completed,
                "resolved": sorted(resolved),
                "unresolved": sorted(unresolved),
                "empty_patch": sorted(empty_patch),
                "error": sorted(error),
            }
        )
    out.extend(unscored_cells(evals, runs, seen_runs))
    # Keep machine names until both scored reports and pending selections have
    # contributed. Only then is it safe to pool by fleet slot.
    machines = collections.defaultdict(set)
    for cell in out:
        name = cell["host"]
        slot = name.split("-", 1)[0]
        # Keep numbered slots in sync with analyze_runs and analyze_reproducibility.
        if re.fullmatch(r"host[0-9]+", slot):
            machines[slot].add(name)
            cell["host"] = slot
        elif cell["evaluation_status"] == "scored":
            cell["host"] = "unknown"
    for slot, names in sorted(machines.items()):
        if len(names) > 1:
            raise SystemExit(
                f"ambiguous fleet slot {slot}: {', '.join(sorted(names))}; "
                "select a single fleet collection"
            )
    task_hosts = {}
    for r in out:
        source = r.pop("_source")
        if r["selected"] is None:
            # Legacy outcomes alone cannot establish ownership of a shard.
            continue
        k = (r["repeat"], r["arm"])
        # These three outcomes partition the selection, including pending shards.
        for outcome in ("resolved", "unresolved", "unscored"):
            for iid in r[outcome]:
                key = (*k, iid)
                if key in task_hosts:
                    raise SystemExit(
                        f"overlapping task {iid!r} in repeat {k[0]} arm {k[1]}: "
                        f"{task_hosts[key]} and {source}"
                    )
                task_hosts[key] = source
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--evals",
        default=f"{L4}/runs",
        help="root holding collected per-host eval trees",
    )
    ap.add_argument(
        "--runs",
        help="current collected run tree with the matching per-host out/ directories",
    )
    ap.add_argument(
        "--allow-legacy",
        action="store_true",
        help="explicitly read unverified historical evaluations",
    )
    ap.add_argument("-o", "--out", default=f"{L4}/reports/solve_rate.json")
    args = ap.parse_args()

    reports = _collect_reports(
        args.evals, args.runs, args.allow_legacy, require_selection=True
    )
    if not reports:
        raise SystemExit(f"no evaluation reports found under {args.evals}")

    by_repeat_arm = collections.defaultdict(
        lambda: {
            "submitted": 0,
            "selected": 0,
            "resolved": 0,
            "unresolved": [],
            "unscored": [],
            "hosts_scored": 0,
            "empty": [],
            "error": [],
        }
    )
    fail_counter = collections.Counter()
    seen_cells = collections.Counter()
    for r in reports:
        k = (r["repeat"], r["arm"])
        acc = by_repeat_arm[k]
        acc["submitted"] += r["submitted"] or 0
        acc["selected"] += r["selected"]
        acc["resolved"] += len(r["resolved"])
        acc["unresolved"] += r["unresolved"]
        acc["unscored"] += r["unscored"]
        acc["hosts_scored"] += r["evaluation_status"] == "scored"
        acc["empty"] += r["empty_patch"]
        acc["error"] += r["error"]
        seen_cells[k] += 1
        for iid in r["unresolved"]:
            fail_counter[iid] += 1

    per_arm = {}
    for (rep, arm), acc in sorted(by_repeat_arm.items()):
        sub = acc["submitted"]
        selected = acc["selected"]
        per_arm[f"repeat{rep}-arm{arm}"] = {
            "hosts_attempted": seen_cells[(rep, arm)],
            "hosts_scored": acc["hosts_scored"],
            "evaluation_complete": not acc["unscored"],
            "unscored_ids": sorted(acc["unscored"]),
            "submitted": sub,
            "selected": selected,
            "resolved": acc["resolved"],
            "solve_rate_pct": round(acc["resolved"] / selected * 100, 1)
            if selected and not acc["unscored"]
            else None,
            "unresolved_ids": sorted(acc["unresolved"]),
            "empty_patch_ids": sorted(acc["empty"]),
            "error_ids": sorted(acc["error"]),
        }

    arm_totals = {}
    for arm in sorted({a for _, a in by_repeat_arm}):
        sub = sum(v["submitted"] for k, v in per_arm.items() if k.endswith(f"arm{arm}"))
        res = sum(v["resolved"] for k, v in per_arm.items() if k.endswith(f"arm{arm}"))
        selected = sum(
            v["selected"] for k, v in per_arm.items() if k.endswith(f"arm{arm}")
        )
        complete = all(
            v["evaluation_complete"]
            for k, v in per_arm.items()
            if k.endswith(f"arm{arm}")
        )
        if selected:
            # 成功数不能超过已提交 patch 数；缺失评分的 cell 不得从分母静默消失。
            if res > sub:
                raise SystemExit(
                    f"arm {arm}: resolved {res} > submitted {sub}; an eval report is "
                    "missing submitted_instances -- fix the inputs, do not pool"
                )
            arm_totals[arm] = {
                "submitted": sub,
                "selected": selected,
                "resolved": res,
                "evaluation_complete": complete,
                "solve_rate_pct": round(res / selected * 100, 1) if complete else None,
            }

    doc = {
        "metric": "SWE-bench resolved: FAIL_TO_PASS must flip to passing and "
        "PASS_TO_PASS must stay passing; anything less is unresolved",
        "caveat": "the corpus is guided -- prompts name the file to edit and often "
        "reproduce gold-patch lines -- so this rate characterises the "
        "corpus as much as the agent and is not comparable to published "
        "SWE-bench numbers",
        "prediction_verification": "legacy_unverified"
        if any(row["prediction_verification"] == "legacy_unverified" for row in reports)
        else "incomplete"
        if any(
            row["evaluation_status"] in {"unscored", "incomplete"} for row in reports
        )
        else "current",
        "cells": reports,
        "per_repeat_arm": per_arm,
        "pooled_by_arm_over_repeats": arm_totals,
        "instances_failing_most_often": [
            {"instance_id": iid, "failed_cells": n}
            for iid, n in fail_counter.most_common(20)
        ],
    }
    os.makedirs(os.path.dirname(args.out) or os.curdir, exist_ok=True)
    with open(args.out, "w") as fh:
        fh.write(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {args.out}")
    for arm, v in sorted(arm_totals.items()):
        print(
            f"  arm {arm}: {v['resolved']}/{v['selected']} selected tasks = {v['solve_rate_pct']}%"
        )
    print(
        "  most frequent failures:",
        ", ".join(
            f"{i['instance_id']}({i['failed_cells']})"
            for i in doc["instances_failing_most_often"][:6]
        )
        or "none",
    )


if __name__ == "__main__":
    main()
