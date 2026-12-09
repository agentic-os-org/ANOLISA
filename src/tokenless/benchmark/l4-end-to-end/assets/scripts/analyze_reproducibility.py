#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""Quantify run-to-run reproducibility across repeats of the same greedy sweep.

The repeats were executed at the runner's default temperature, which is
``temperature=0``. Nothing here is a sampling error bar: at greedy decoding the
seed is inert, so what varies between repeats is server-side nondeterminism plus
the agent's own reaction to it (tool ordering, retries, wall-clock). That makes
this the right tool to answer "how stable is a single L4 number", and the wrong
tool to answer "what is the variance of the model".

For every arm and every instance measured in two or more repeats it reports the
spread of prompt tokens and requests as a coefficient of variation, plus how often
the agent's success/patch verdict itself flipped between repeats -- a verdict flip
matters more than a token wobble, because it changes which instances survive the
pairing filter and therefore moves every downstream ratio.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import statistics as st
import sys

from analyze_runs import ACTIVATION_FAILURE_MARKERS

EXCLUSION_NOTICE = "token-report instance exclusions (per-turn vs aggregate mismatch):"

HERE = os.path.dirname(os.path.abspath(__file__))
L4 = os.path.normpath(os.path.join(HERE, "..", ".."))


def hosts(runs):
    out = {}
    ignored = []
    for d in sorted(glob.glob(f"{glob.escape(runs)}/host*")):
        if not os.path.isdir(d):
            continue
        name = os.path.basename(d)
        slot = name.split("-", 1)[0]
        # Match the numbered slots used by the solve-rate report.
        if not re.fullmatch(r"host[0-9]+", slot):
            arms = glob.iglob(f"{glob.escape(d)}/out/repeat-*/arm-*")
            if any(os.path.isdir(arm) for arm in arms):
                raise SystemExit(f"run data in {name}: expected host<N>[-suffix] under {runs}")
            ignored.append(name)
            continue
        if slot in out:
            raise SystemExit(
                f"ambiguous fleet slot {slot}: {out[slot]} and {name}; select a single fleet collection"
            )
        out[slot] = name
    if not out:
        found = f" (found: {', '.join(ignored)})" if ignored else ""
        raise SystemExit(f"no numbered host<N>[-suffix] run trees under {runs}{found}")
    return out


def publication_failed(base):
    # Older runners logged exclusions before mv. A second collect keeps a
    # destination-only report, so its presence cannot prove publication.
    selection = f"{base}/selection.json"
    if os.path.exists(selection):
        try:
            with open(selection, encoding="utf-8") as stream:
                attempt = json.load(stream)
        except (OSError, ValueError):
            return True
        if not isinstance(attempt, dict):
            return True
        if "attempt_complete" in attempt or "attempt_exit" in attempt:
            return (
                attempt.get("attempt_complete") is not True
                or attempt.get("attempt_exit") != 0
            )
    # Pre-status runs leave the unpublished mktemp candidate beside report.json.
    return bool(glob.glob(f"{glob.escape(base)}/.token-report.*"))


def read_cell(runs, hdir, repeat, arm):
    """Per-instance token/verdict facts for one host x arm x repeat, or None.

    Instances whose per-turn sum disagrees with OpenClaw's own session aggregate
    are dropped here rather than downstream: their token pair is known-corrupt, so
    including them would report harness drift as model drift.
    """
    summary_path = f"{runs}/{hdir}/out/repeat-{repeat}/sweep-summary.txt"
    if not os.path.exists(summary_path):
        return None
    completed, active = False, False
    in_arm = failed = flagged = False
    excluded = set()
    with open(summary_path, encoding="utf-8") as summary:
        for line in summary:
            start = re.search(r"sweep repeat=\d+ arms=([^ ]+)", line)
            if start:
                active = arm in start.group(1).split(",")
                if active:
                    completed = in_arm = failed = False
                    excluded.clear()
            elif active and line.startswith("[sweep] --- arm "):
                in_arm = line.split()[3:4] == [arm]
                if in_arm:
                    failed = False
                    excluded.clear()
            elif active and "all arms produced evidence-backed results" in line:
                completed = True
                flagged = False
            elif active and (
                bad := re.search(r"arms whose evidence did not hold:([^\n]*)", line)
            ):
                # Older sweeps flagged the whole arm for a per-instance
                # mismatch. Be stricter than guard_clean: without a notice
                # we cannot distinguish that case from an unlogged failure.
                # A report left on disk may belong to an earlier attempt.
                flagged = arm in bad.group(1).split()
                completed = not flagged or (bool(excluded) and not failed)
            elif active and in_arm:
                if any(marker in line for marker in ACTIVATION_FAILURE_MARKERS):
                    failed = True
                if line.removeprefix("[sweep]").lstrip().startswith(EXCLUSION_NOTICE):
                    excluded.update(line.partition(EXCLUSION_NOTICE)[2].split())
    if not completed:
        return None
    base = f"{runs}/{hdir}/out/repeat-{repeat}/arm-{arm}"
    if flagged and publication_failed(base):
        return None
    rep_path = f"{base}/report.json"
    if not os.path.exists(rep_path):
        return None
    inst = json.load(open(rep_path)).get("instances", {})
    out = {}
    for f in glob.glob(f"{glob.escape(base)}/run/results/*.json"):
        res = json.load(open(f))
        iid = res["instance_id"]
        tok = inst.get(iid)
        if iid in excluded or not tok or tok.get("aggregate_agrees") is False:
            continue
        out[iid] = {
            "prompt_tokens": tok.get("prompt_tokens"),
            "requests": tok.get("requests"),
            "ok": bool(res.get("success")) and bool(res.get("patch_produced")),
            "duration": res.get("duration_seconds"),
        }
    return out


def is_usable_measurement(value: object) -> bool:
    """A nonnegative reading that can participate in report statistics."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def cv(values):
    """Coefficient of variation in percent; 0.0 for identical nonzero values."""
    usable = [v for v in values if is_usable_measurement(v)]
    if len(usable) < 2:
        return None
    if 0 < max(usable) < sys.float_info.min:
        # A subnormal mean or spread can round to zero. Scaling by a power
        # of two preserves the ratio without rounding the inputs.
        usable = [v / sys.float_info.min for v in usable]
    try:
        mean = st.mean(usable)
        if not mean:
            return None
        spread = st.pstdev(usable) / mean * 100
    except (OverflowError, AssertionError):
        # Older statistics implementations can assert on subnormal readings.
        return None
    return round(spread, 2) if math.isfinite(spread) else None


def summarise(series):
    """Aggregate per-instance spreads into one arm-level stability figure."""
    tok = [
        s for s in (cv(v["prompt_tokens"] for v in i) for i in series) if s is not None
    ]
    req = [s for s in (cv(v["requests"] for v in i) for i in series) if s is not None]
    wall = [s for s in (cv(v["duration"] for v in i) for i in series) if s is not None]
    flips = sum(1 for i in series if len({v["ok"] for v in i}) > 1)
    omitted_readings = {
        name: sum(
            not is_usable_measurement(observation[field])
            for observations in series
            for observation in observations
        )
        for name, field in (
            ("prompt_tokens", "prompt_tokens"),
            ("requests", "requests"),
            ("wall_clock", "duration"),
        )
    }
    # Bit-identical totals require a usable reading for every compared repeat.
    identical = 0
    for observations in series:
        values = [v["prompt_tokens"] for v in observations]
        if all(is_usable_measurement(v) for v in values) and len(set(values)) == 1:
            identical += 1
    return {
        "instances_compared": len(series),
        "omitted_readings": omitted_readings,
        "instances_bit_identical_prompt_tokens": identical,
        "verdict_flips": flips,
        "prompt_tokens_cv_pct": {
            "median": round(st.median(tok), 2) if tok else None,
            "max": max(tok) if tok else None,
            "instances": len(tok),
        },
        "requests_cv_pct": {
            "median": round(st.median(req), 2) if req else None,
            "max": max(req) if req else None,
            "instances": len(req),
        },
        "wall_clock_cv_pct": {
            "median": round(st.median(wall), 2) if wall else None,
            "max": max(wall) if wall else None,
            "instances": len(wall),
        },
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", default=f"{L4}/runs")
    ap.add_argument(
        "--repeats",
        default="1,2,3,4,5",
        help="comma-separated repeat indices to compare",
    )
    ap.add_argument("-o", "--out", default=f"{L4}/reports/reproducibility.json")
    args = ap.parse_args()

    try:
        repeats = [int(index) for index in args.repeats.split(",")]
    except ValueError:
        ap.error("--repeats must be a comma-separated list of integer repeat indices")
    hosts_map = hosts(args.runs)
    # Arms actually on disk across the requested repeats, not a hardcoded a-d, so
    # a wider sweep is compared rather than silently trimmed.
    arms = sorted(
        {
            os.path.basename(d).split("-", 1)[1]
            for hdir in hosts_map.values()
            for r in repeats
            for d in glob.glob(
                f"{glob.escape(args.runs)}/{glob.escape(hdir)}/out/repeat-{r}/arm-*"
            )
            if os.path.isdir(d) and re.fullmatch("arm-[a-z]", os.path.basename(d))
        }
    )

    per_arm, coverage, excluded_cells = {}, {}, []
    for arm in arms:
        series, present = [], {}
        for host, hdir in hosts_map.items():
            cells = {}
            for r in repeats:
                cell = read_cell(args.runs, hdir, r, arm)
                if cell is not None:
                    cells[r] = cell
                    # A completed empty repeat still constrains the intersection.
                    if cell:
                        continue
                    reason = "all instances excluded or no results"
                elif os.path.isdir(f"{args.runs}/{hdir}/out/repeat-{r}/arm-{arm}"):
                    reason = "incomplete or invalid attempt/report"
                else:
                    continue
                excluded_cells.append(
                    {"host": host, "arm": arm, "repeat": r, "reason": reason}
                )
            present[host] = sorted(cells)
            common = (
                set.intersection(*(set(c) for c in cells.values())) if cells else set()
            )
            for iid in sorted(common):
                obs = [cells[r][iid] for r in sorted(cells)]
                if len(obs) >= 2:
                    series.append(obs)
        coverage[arm] = present
        per_arm[arm] = summarise(series) if series else {"instances_compared": 0}

    doc = {
        "method": "per-instance spread across repeats of the same greedy (temp=0) "
        "sweep; measures reproducibility and server-side nondeterminism, "
        "NOT sampling variance -- the seed is inert at temperature 0",
        "excluded_cells": excluded_cells,
        "repeats_requested": repeats,
        "repeats_present_by_arm_host": coverage,
        "excluded": "instances whose per-turn token sum disagrees with OpenClaw's "
        "session aggregate (known upstream turn-row loss). Per-metric CV uses "
        "at least two nonnegative finite readings. omitted_readings counts missing "
        "and invalid readings across the compared repeats.",
        "by_arm": per_arm,
    }
    os.makedirs(os.path.dirname(args.out) or os.curdir, exist_ok=True)
    with open(args.out, "w") as fh:
        fh.write(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {args.out}")
    for arm, s in per_arm.items():
        print(
            f"  arm {arm}: n={s.get('instances_compared')} "
            f"flips={s.get('verdict_flips')} "
            f"tok_cv_med={s.get('prompt_tokens_cv_pct', {}).get('median')}"
        )


if __name__ == "__main__":
    main()
