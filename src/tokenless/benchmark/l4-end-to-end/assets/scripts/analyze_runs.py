#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
#
# Recompute every figure the L4 report cites, from the recovered run trees, into
# reports/report.json. The markdown report quotes this file and nothing else, so
# the prose and the numbers cannot drift apart.
#
# Usage (from the anolisa repo root, or with --runs pointing at a run tree):
#     python3 src/tokenless/benchmark/l4-end-to-end/assets/scripts/analyze_runs.py
#
# The run trees themselves are gitignored and machine-specific: this script is
# committed, its inputs are not. It is read-only with respect to the run trees.
"""Emit reports/report.json for the L4 end-to-end report."""

from __future__ import annotations

import argparse
import glob
import json
import os
import random
import re
import stat
import statistics as st
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
L4 = os.path.normpath(os.path.join(HERE, "..", ".."))
ARMS = ["a", "b", "c", "d"]
# Arms that route through a headroom proxy (everything but the baseline `a` and
# the tokenless hook `b`); only these have a proxy request log to read. Kept in
# step with DESIGN["arm_definitions"] and remote_run.sh's arm_spec.
PROXY_ARMS = ("c", "d", "e", "f")

# Bootstrap resample count and seed. Fixed so a re-run of this script on the same
# run tree reproduces the published intervals byte for byte.
BOOTSTRAP_REPS = 5000
BOOTSTRAP_SEED = 42

# Which repeat's tree every reader below resolves against. A campaign runs several
# repeats side by side under out/repeat-N, and mixing two of them into one pooled
# statistic would silently average away the very drift the repeats measure. Set
# once from --repeat rather than threaded through every function, because a single
# reader left on the default would produce a plausible mixed-repeat number.
REPEAT = 1


def glob_under(directory: str, pattern: str) -> list[str]:
    """Match a pattern below a literal directory path."""
    return glob.glob(os.path.join(glob.escape(directory), pattern))


def hosts(runs: str) -> dict[str, str]:
    """Map `hostN` to its on-disk directory name, which carries the IP."""
    out = {}
    ignored = []
    for d in sorted(glob_under(runs, "host*")):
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


def arm_dir(runs: str, hosts_map: dict[str, str], host: str, arm: str) -> str:
    return f"{runs}/{hosts_map[host]}/out/repeat-{REPEAT}/arm-{arm}"


def discover_arms(runs: str, hosts_map: dict[str, str]) -> list[str]:
    """Arm letters that actually have a run tree, across all hosts.

    Deriving the set from disk rather than trusting the ``a,b,c,d`` default keeps
    the analysis from silently ignoring an arm the sweep was told to run: a
    ``L4_ARMS=a,b,c,d,e,f`` campaign would otherwise be read as four arms, with
    e/f dropped from every metric and no trace of the omission in report.json.
    """
    found = set()
    for hdir in hosts_map.values():
        for d in glob_under(f"{runs}/{hdir}/out/repeat-{REPEAT}", "arm-*"):
            letter = os.path.basename(d).split("-", 1)[1]
            if os.path.isdir(d) and re.fullmatch("[a-z]", letter):
                found.add(letter)
    return sorted(found)


def _allow_missing_report(clean, host, arm) -> bool:
    return clean is not None and not clean[host][arm]


def _has_report_file(path: str) -> bool:
    # Unlike isfile(), keep permission and I/O errors visible to the operator.
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except FileNotFoundError:
        return False


def load_arm(runs, hosts_map, host, arm, *, allow_missing_report=False):
    """Return the arm's token report (or None if no file and allowed) and its
    per-instance result documents."""
    d = arm_dir(runs, hosts_map, host, arm)
    report_path = f"{d}/report.json"
    if allow_missing_report and not _has_report_file(report_path):
        rep = None
    else:
        with open(report_path, encoding="utf-8") as report_file:
            rep = json.load(report_file)
        if not isinstance(rep, dict):
            raise ValueError(
                f"Expected JSON object in {report_path}, got {type(rep).__name__}"
            )
    res = {}
    for f in glob_under(d, "run/results/*.json"):
        o = json.load(open(f))
        res[o["instance_id"]] = o
    return rep, res


# Markers that mean an arm's *activation* evidence failed, i.e. the arm may not have
# been running the component it claims. These void a host x arm cell outright.
# A `token-report instance exclusions` line is deliberately NOT here: it fires when one
# instance's per-turn token sum disagrees with the aggregate OpenClaw recorded for
# the same session, which invalidates that instance's numbers and nothing else.
# `paired()` drops those instances individually, so voiding the other eleven would
# discard valid measurements. Sweeps run before this distinction existed recorded
# token-only failures as arm failures, so the reason is re-derived here to keep
# every repeat on one rule.
ACTIVATION_FAILURE_MARKERS = (
    "GUARD FAILED",
    "token-report refused arm ",
    "OPENCLAW_HEADROOM_NO_PROXY_TRAFFIC",
    "plugin not found",
    "PER_CASE_PROMPT_SKIPPED",
    "per-case prompts served for",
    "activation evidence MISSING",
    "foreign flag leaked",
    "never became ready",
    "config does not reference port",
    "config missing",
)


def guard_clean(runs, hosts_map, repeat):
    """Derive each host's per-arm evidence verdict from its sweep summary.

    ``repeat`` has no default on purpose: a reader left on repeat 1 while the rest
    of the analysis ran another repeat would silently mix trees (the reversed
    anti-pattern the module header warns about), so the caller must state it.

    The summary is an append log across whole and partial re-runs. Each verdict
    therefore updates only the arms named by its preceding ``sweep ... arms=``
    marker; the last verdict for each arm wins. This preserves an earlier A/B/D
    verdict when a later repair run executes C alone.

    A flagged arm is voided when its final attempt failed activation or report
    generation (see :data:`ACTIVATION_FAILURE_MARKERS`).
    """
    start_re = re.compile(r"sweep repeat=\d+ arms=([^ ]+)")
    arm_re = re.compile(r"^\[sweep\] --- arm (\S+)")
    bad_re = re.compile(r"arms whose evidence did not hold:([^\n]*)")
    out = {}
    for host, hdir in hosts_map.items():
        path = f"{runs}/{hdir}/out/repeat-{repeat}/sweep-summary.txt"
        if not os.path.exists(path):
            raise SystemExit(f"{host}: sweep-summary.txt missing; cannot derive guards")
        text = open(path, errors="ignore").read()
        activation_failed: dict[str, bool] = {}
        active_arm = None
        verdict = {a: None for a in ARMS}
        current = set(ARMS)
        for line in text.splitlines():
            start = start_re.search(line)
            if start:
                current = set(start.group(1).split(","))
                # 新 attempt 未完成时，旧 verdict 不再有效；未重跑的其他臂仍保留。
                for arm in current:
                    verdict[arm] = None
                # A retry can fail while archiving the old run, before its
                # first arm marker. Only this sweep can explain a flagged arm.
                active_arm = None
                activation_failed.clear()
                continue
            if marker := arm_re.match(line):
                active_arm = marker.group(1)
                activation_failed[active_arm] = False
            if active_arm and any(mark in line for mark in ACTIVATION_FAILURE_MARKERS):
                activation_failed[active_arm] = True
            bad = bad_re.search(line)
            if bad:
                flagged = set(bad.group(1).split())
                for arm in current:
                    voided = arm in flagged and activation_failed.get(arm, True)
                    verdict[arm] = 0 if voided else 1
            elif "all arms produced evidence-backed results" in line:
                for arm in current:
                    verdict[arm] = 1
        missing = [arm for arm, value in verdict.items() if value is None]
        if missing:
            raise SystemExit(f"{host}: sweep summary has no verdict for arms {missing}")
        out[host] = verdict
    return out


def ok_instance(o):
    """An instance is comparable only if it succeeded and actually emitted a patch."""
    rc = str(o.get("openclaw_returncode"))
    return bool(o.get("success")) and o.get("patch_produced") and rc in ("0", "None")


def boot_ci(vals, reps=BOOTSTRAP_REPS):
    """Percentile bootstrap CI of the median. Input order must already be stable."""
    if len(vals) < 2:
        return [None, None]
    random.seed(BOOTSTRAP_SEED)
    n = len(vals)
    meds = sorted(
        st.median([vals[random.randrange(n)] for _ in range(n)]) for _ in range(reps)
    )
    return [round(meds[int(0.025 * reps)], 4), round(meds[int(0.975 * reps)], 4)]


def disputed_instances(report: dict) -> set[str]:
    """Collect instances flagged by the summary or their own billing row.

    A mismatch makes that instance's turn totals unreliable. Keep the
    independent measurements for other instances in the same host cell.
    """
    aggregate = report.get("totals", {})
    if not isinstance(aggregate, dict):
        raise ValueError("Expected a totals object in the L4 token report")
    disputed = aggregate.get("instances_with_disagreeing_aggregate", [])
    if not isinstance(disputed, list) or not all(
        isinstance(iid, str) and iid for iid in disputed
    ):
        raise ValueError("Invalid totals.instances_with_disagreeing_aggregate")
    rows = report.get("instances", {})
    if not isinstance(rows, dict):
        raise ValueError(
            f"Expected an instances object in the L4 token report, got {type(rows).__name__}"
        )
    # A row without aggregate_agrees is uncorroborated. Only explicit False rejects it.
    return set(disputed) | {
        iid
        for iid, row in rows.items()
        if isinstance(row, dict) and row.get("aggregate_agrees") is False
    }


def _pair_is_clean(clean, host, target):
    return clean[host]["a"] and clean[host][target]


def paired(runs, hosts_map, clean, target, clean_only):
    """Per-instance target/baseline ratios, pooled across hosts.

    Pairing is within an instance, so per-instance difficulty and the host both
    cancel. `clean_only` restricts to host x arm cells whose evidence held.
    """
    pt, rq = [], []
    owners = {}
    for host in hosts_map:
        if clean_only and not _pair_is_clean(clean, host, target):
            continue
        arep, ares = load_arm(
            runs, hosts_map, host, "a", allow_missing_report=_allow_missing_report(clean, host, "a")
        )
        brep, bres = load_arm(
            runs, hosts_map, host, target, allow_missing_report=_allow_missing_report(clean, host, target)
        )
        if arep is None or brep is None:
            continue
        ainst, binst = arep["instances"], brep["instances"]
        # Sorted: set iteration order varies with per-process string hash
        # randomization and the bootstrap draws indices positionally, so an
        # unsorted order makes the published CI bounds jitter between runs.
        rejected = disputed_instances(arep) | disputed_instances(brep)
        for iid in sorted((set(ares) & set(bres)) - rejected):
            if not (ok_instance(ares[iid]) and ok_instance(bres[iid])):
                continue
            a, b = ainst.get(iid), binst.get(iid)
            if not a or not b:
                continue
            if not a.get("prompt_tokens"):
                continue
            pt.append(b["prompt_tokens"] / a["prompt_tokens"])
            if a.get("requests"):
                rq.append(b["requests"] / a["requests"])
            # Only pairs admitted to this pool carry statistical weight.
            if iid in owners:
                raise SystemExit(
                    f"overlapping task {iid!r} in repeat {REPEAT} arms a/{target}: "
                    f"{owners[iid]} and {hosts_map[host]}"
                )
            owners[iid] = hosts_map[host]
    return {
        "n": len(pt),
        "prompt_token_ratio_median": round(st.median(pt), 4) if pt else None,
        "prompt_token_ratio_ci95": boot_ci(pt),
        "requests_ratio_median": round(st.median(rq), 4) if rq else None,
        "requests_ratio_ci95": boot_ci(rq),
    }


def paired_pools(runs, hosts_map, clean, targets):
    """Reuse the fixed-seed intervals when both pools have the same ordered pairs."""
    guarded = {}
    salvage = {}
    for target in targets:
        guarded[target] = paired(runs, hosts_map, clean, target, True)
        if all(_pair_is_clean(clean, host, target) for host in hosts_map):
            salvage[target] = guarded[target]
        else:
            salvage[target] = paired(runs, hosts_map, clean, target, False)
    return {"guard_clean_pool": guarded, "salvage_all_hosts_pool": salvage}


def _count(value):
    """A usage field is a non-negative int, or unknown (same rule as reportgen count())."""
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        else None
    )


def totals(runs, hosts_map, clean=None):
    """Absolute per-arm aggregates across every host cell that produced a
    report.json (regardless of guard_clean_map). Bases differ per arm, so only
    the within-arm cache composition is cross-comparable; guard-refused cells
    without a report.json are listed in ``host_cells_without_report``, and
    token totals are ``None`` when no host cell produced a report."""
    out = {}
    metrics = ("requests", "prompt_tokens", "input_tokens", "cache_read_tokens", "output_tokens")
    cache_metrics = ("prompt_tokens", "input_tokens", "cache_read_tokens")
    for a in ARMS:
        instances = 0
        g = dict.fromkeys(metrics, 0)
        durations = []
        excluded = 0
        measured_cells = 0
        unmeasured_hosts = []
        for host in hosts_map:
            rep, res = load_arm(
                runs, hosts_map, host, a, allow_missing_report=_allow_missing_report(clean, host, a)
            )
            if rep is not None:
                measured_cells += 1
                cell_totals = rep.get("totals", {})
                # token-report keeps disputed turns in its raw totals for diagnosis.
                # Pool the remaining instances when a cell contains exclusions.
                rejected = disputed_instances(rep)
                if rejected:
                    if "instances" not in rep:
                        raise ValueError("Expected instances to recompute disputed L4 totals")
                    # Recompute even for a stale list, but count only rows actually omitted.
                    rejected.intersection_update(rep["instances"])
                    excluded += len(rejected)
                    retained = [
                        usage for iid, usage in rep["instances"].items() if iid not in rejected
                    ]
                    cell_totals = {}
                    for metric in metrics:
                        if metric in cache_metrics:
                            values = [_count(row.get(metric)) for row in retained]
                            cell_totals[metric] = (
                                sum(values) if all(v is not None for v in values) else None
                            )
                        else:
                            cell_totals[metric] = sum(
                                (row.get(metric) or 0) for row in retained
                            )
                    instances += len(retained)
                else:
                    raw_instances = _count(cell_totals.get("instances"))
                    instances += (
                        raw_instances
                        if raw_instances is not None
                        else len(rep.get("instances", {}))
                    )
                # Sticky unknown per cache-composition metric across measured
                # hosts: if any contributing host lacks a valid non-negative int
                # for prompt_tokens, input_tokens, or cache_read_tokens, keep
                # the pooled arm total as None rather than summing a partial
                # pool into a fake zero. Non-cache metrics (requests,
                # output_tokens) preserve the existing zero-default aggregation.
                for metric in metrics:
                    if metric in cache_metrics:
                        value = _count(cell_totals.get(metric))
                        if value is None:
                            if g[metric] is not None:
                                sys.stderr.write(
                                    f"[analyze_runs] note: arm={a} host={host} has incomplete "
                                    f"usage metric '{metric}'; propagating null total\n"
                                )
                            g[metric] = None
                        elif g[metric] is not None:
                            g[metric] += value
                    else:
                        g[metric] += cell_totals.get(metric) or 0
            else:
                unmeasured_hosts.append(host)
            durations += [
                o["duration_seconds"]
                for o in res.values()
                if o.get("duration_seconds") is not None
            ]
        # prompt_tokens = input_tokens + cache_read_tokens, so fresh_input_share
        # and cache_read_share are complementary halves of one cache composition.
        # Withhold both shares whenever either component or prompt_tokens is
        # unknown (or zero) so fresh_input_share cannot publish a fabricated 1.0
        # zero-cache reading while cache_read_share is null.
        pt = g["prompt_tokens"]
        it = g["input_tokens"]
        cr = g["cache_read_tokens"]
        cache_composition_known = (
            bool(measured_cells) and bool(pt) and it is not None and cr is not None
        )
        out[a] = dict(
            instances=instances if measured_cells else None,
            **{k: (v if measured_cells else None) for k, v in g.items()},
            excluded_billing_instances=excluded,
            host_cells_without_report=unmeasured_hosts,
            fresh_input_share=round(it / pt, 4) if cache_composition_known else None,
            cache_read_share=round(cr / pt, 4) if cache_composition_known else None,
            median_duration_seconds=round(st.median(durations), 1)
            if durations
            else None,
        )
    return out


def proxy(runs, hosts_map):
    """Wire-level savings from the comparison side's own per-request proxy log."""
    out = {}
    for arm in [a for a in ARMS if a in PROXY_ARMS]:
        orig = opt = n = active = 0
        per_host = {}
        for host, hdir in hosts_map.items():
            jf = f"{runs}/{hdir}/logs/proxy_{arm}.repeat{REPEAT}.requests.jsonl"
            if not os.path.exists(jf):
                continue
            ho = hp = 0
            for line in open(jf):
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                n += 1
                ho += r.get("input_tokens_original") or 0
                hp += r.get("input_tokens_optimized") or 0
                if (r.get("tokens_saved") or 0) > 0:
                    active += 1
            orig += ho
            opt += hp
            per_host[host] = round((ho - hp) / ho * 100, 2) if ho else None
        vals = sorted(v for v in per_host.values() if v is not None)
        # No requests and "ran but saved nothing" must not both read as 0.0: an
        # arm with no proxy log has no data (null), a different verdict from a
        # measured zero. Null tells the reader the wire metric is simply absent
        # for this arm rather than that compression achieved nothing.
        out[arm] = {
            "has_data": n > 0,
            "requests": n,
            "orig_input_tokens": orig,
            "optimized_input_tokens": opt,
            "tokens_saved": (orig - opt) if orig else None,
            "wire_savings_pct": round((orig - opt) / orig * 100, 2) if orig else None,
            "requests_active_pct": round(active / n * 100, 1) if n else None,
            "wire_savings_pct_by_host": per_host,
            "wire_savings_pct_range": [vals[0], vals[-1]] if vals else None,
        }
    return out


def _is_strong_activation(path: str) -> tuple[bool, bool]:
    """Return ``(is_strong, is_unreadable)`` for the evidence file at *path*.

    Matches ``check_instance_evidence`` in ``remote_run.sh``: non-boolean truthy
    values (such as ``"false"`` or ``1``), non-object JSON roots, invalid UTF-8,
    malformed or deeply nested JSON, and unreadable files degrade to weak so one
    corrupt evidence file cannot abort the campaign report.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError, RecursionError):
        # Limit recovery to I/O and decoding failures, including deep JSON.
        return False, True
    if not isinstance(doc, dict):
        return False, True
    return doc.get("strong") is True, False


def tokenless_activation(runs, hosts_map):
    """Structural activation evidence for the component under test."""
    out = {}
    for host in hosts_map:
        files = glob_under(
            arm_dir(runs, hosts_map, host, "b"), "run/openclaw-tokenless-evidence/*.json"
        )
        strong = 0
        unreadable = 0
        examples = []
        for path in sorted(files):
            is_strong, is_unreadable = _is_strong_activation(path)
            strong += is_strong
            unreadable += is_unreadable
            if is_unreadable and len(examples) < 5:
                examples.append(os.path.basename(path))
        if unreadable:
            sys.stderr.write(
                f"[analyze_runs] note: host={host} has {unreadable} unreadable or "
                f"non-object tokenless evidence file(s); counting as weak. "
                f"examples: {json.dumps(examples)}\n"
            )
        out[host] = {
            "instances": len(files),
            "strong": strong,
        }
    return out


def prompt_corpus(runs, hosts_map):
    """Prompt sizes and the positive per-case-prompt check.

    Counting the instances the loader actually served is stronger evidence than
    the absence of a PER_CASE_PROMPT_SKIPPED warning, so both are recorded.
    """
    sizes, loaded, prov = {}, {}, {}
    pat = re.compile(r"CUSTOM_PROMPT_LOADED instance=(\S+) file=(\S+) size=(\d+)")
    for host, hdir in hosts_map.items():
        for arm in ARMS:
            lf = f"{runs}/{hdir}/out/repeat-{REPEAT}/arm-{arm}/run/swe-runner.run.log"
            if not os.path.exists(lf):
                continue
            seen = set()
            for m in pat.finditer(open(lf, errors="ignore").read()):
                seen.add(m.group(1))
                sizes[m.group(1)] = int(m.group(3))
            loaded[f"{host}/arm-{arm}"] = len(seen)
        pf = f"{runs}/{hdir}/prompts.provenance"
        if os.path.exists(pf):
            with open(pf, encoding="utf-8") as provenance_file:
                prov[host] = dict(
                    line.strip().split("=", 1)
                    for line in provenance_file
                    if "=" in line
                )
    v = sorted(sizes.values())
    return {
        "provenance_by_host": prov,
        "custom_prompt_loaded_per_host_arm": loaded,
        "instances_with_prompt": len(sizes),
        "prompt_bytes": {
            "min": v[0],
            "median": int(st.median(v)),
            "max": v[-1],
            "total": sum(v),
        }
        if v
        else None,
    }


def prompt_guidance(runs, hosts_map):
    """How much the guided prompts give away.

    The named-source-file counts and the gold-patch disclosure both need inputs
    absent from this repository (the prompt corpus and the SWE-bench gold
    patches), so they are produced on a benchmark host by
    ``audit_prompt_disclosure.py`` and picked up here from the run tree if that
    artefact was synced back. When it is missing the disclosure block is marked
    unaudited rather than filled from the archive host's audit of a different,
    earlier corpus — that audit is reported only as an instance overlap so no
    rate from it can leak in.
    """
    audits = {}
    corpus_files = {}
    for host, hdir in hosts_map.items():
        p = f"{runs}/{hdir}/prompt_disclosure_audit.json"
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as audit_file:
                    audits[host] = json.load(audit_file)
            except (OSError, json.JSONDecodeError) as error:
                raise SystemExit(f"{host}: unreadable prompt disclosure audit: {error}")
        pp = f"{runs}/{hdir}/prompts.provenance"
        if os.path.exists(pp):
            with open(pp, encoding="utf-8") as provenance_file:
                values = dict(
                    line.strip().split("=", 1)
                    for line in provenance_file
                    if "=" in line
                )
            try:
                corpus_files[host] = int(values["corpus_files"])
            except (KeyError, ValueError):
                corpus_files[host] = None

    if not audits:
        disclosure = {
            "audited": False,
            "note": "run audit_prompt_disclosure.py on every benchmark host and "
            "sync prompt_disclosure_audit.json into each run tree",
        }
        named = {
            "audited": False,
            "note": "populated from prompt_disclosure_audit.json when synced back",
        }
    else:
        def agree_on(definition, fields):
            # Shard membership and row order vary by host. Compare each metric
            # only with its own definition and per-prompt inputs.
            if len(audits) < 2:
                return None
            canonical = set()
            for doc in audits.values():
                label = doc.get("summary", {}).get(definition)
                if not label:
                    return False
                rows = [
                    {key: row[key] for key in ("instance_id", *fields) if key in row}
                    for row in doc.get("instances", [])
                ]
                rows.sort(key=lambda r: r.get("instance_id", ""))
                canonical.add((label, json.dumps(rows)))
            return len(canonical) == 1

        consistent = agree_on(
            "method",
            ("gold_added_lines", "gold_added_lines_in_prompt", "added_line_hit_ratio"),
        )
        named_consistent = agree_on(
            "named_definition",
            (
                "gold_files",
                "gold_files_named",
                "gold_files_named_by_basename_only",
                "names_any_gold_file",
            ),
        )
        complete = set(audits) == set(hosts_map)
        methods = {doc.get("summary", {}).get("method") for doc in audits.values()}
        methods.discard(None)

        counts = {host: len(doc.get("instances", [])) for host, doc in audits.items()}
        comparable_hosts = {
            host
            for host in counts
            if host in corpus_files and corpus_files[host] is not None
        }
        mismatches = {
            host: {
                "audit_prompts": counts[host],
                "provenance_corpus_files": corpus_files[host],
            }
            for host in comparable_hosts
            if corpus_files[host] != counts[host]
        }
        size_mismatch = bool(mismatches) if comparable_hosts else None
        first = next(iter(audits.values()))
        all_corpus = first.get("summary", {}).get("all_corpus") if consistent else None
        if all_corpus is not None and not named_consistent:
            # This field counts paths even though it lives next to the line totals.
            all_corpus = {
                k: v for k, v in all_corpus.items() if k != "names_any_gold_file"
            }
        disclosure = {
            "audited": True,
            "campaign_hosts_complete": complete,
            "consistent_across_hosts": consistent,
            "method": next(iter(methods)) if len(methods) == 1 else sorted(methods),
            "measured_shard_by_host": {
                host: doc.get("summary", {}).get("measured_shard")
                for host, doc in audits.items()
            },
            "shard_coverage_by_host": {
                host: doc.get("summary", {}).get("shard_coverage")
                for host, doc in audits.items()
            },
            "all_corpus": all_corpus,
            "audited_prompts_by_host": counts,
            "corpus_files_by_host": corpus_files,
            "corpus_size_mismatch": size_mismatch,
            "corpus_size_mismatches": mismatches,
            # The two counts use different definitions, so a mismatch of N usually
            # means N stray non-prompt files in the synced dir, not a swapped
            # corpus. Spelled out so the flag stays interpretable.
            "corpus_files_definition": "corpus_files counts every regular file in "
            "the synced prompts dir (dotfiles excluded); "
            "audit_prompts counts only ids that resolve "
            "to a SWE-bench gold patch",
        }

        if named_consistent:
            hist = {"0": 0, "1": 0, "2": 0, "3+": 0}
            for row in first.get("instances", []):
                count = row.get("gold_files_named") or 0
                hist["3+" if count >= 3 else str(count)] += 1
            named = {
                "audited": True,
                "campaign_hosts_complete": complete,
                "consistent_across_hosts": named_consistent,
                "source": "derived from prompt_disclosure_audit.json files that "
                "agree across every host",
                "definition": first.get("summary", {}).get("named_definition"),
                "corpus_prompts": len(first.get("instances", [])),
                "prompts_by_files_named": hist,
                "corpus_size_mismatch": size_mismatch,
            }
        else:
            named = {
                "audited": True,
                "campaign_hosts_complete": complete,
                "consistent_across_hosts": named_consistent,
                "corpus_prompts_by_host": counts,
                "prompts_by_files_named": None,
                "note": (
                    "fewer than two host audits synced back; cross-host "
                    "consistency is undefined, so no campaign-wide histogram "
                    "is emitted"
                    if named_consistent is None
                    else "host audit files disagree; no campaign-wide histogram emitted"
                ),
            }

    # Optional cross-check against an earlier, different prompt corpus audited on
    # an evaluation host. That archive is run-specific and is not committed to
    # this repo (see .gitignore: archive/), so the path is read from
    # L4_ARCHIVE_AUDIT when set and skipped otherwise.
    audit = os.environ.get("L4_ARCHIVE_AUDIT", "")
    unrelated = None
    if os.path.exists(audit):
        ids = {o["instance_id"] for o in json.load(open(audit))["instances"]}
        with open(
            f"{L4}/assets/instances/n48-all.txt", encoding="utf-8"
        ) as instance_file:
            sel = {line.strip() for line in instance_file if line.strip()}
        unrelated = {
            "corpus": "an earlier, different prompt corpus on the archive host",
            "audited_prompts": len(ids),
            "measured_instances": len(sel),
            "instances_in_both": len(ids & sel),
            "carried_into_report": "nothing — superseded by the first-party audit",
        }
    return {
        "named_source_files": named,
        "fix_disclosure": disclosure,
        "unrelated_archive_audit": unrelated,
    }


def run_integrity(runs, hosts_map):
    """Per-arm timing, because the arms were not one contiguous sweep on
    every host: some arms survive from an earlier attempt that was re-run."""

    def ts(s):
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()

    out, durations = {}, []
    for host, hdir in hosts_map.items():
        rows = {}
        for arm in ARMS:
            mf = f"{runs}/{hdir}/out/repeat-{REPEAT}/arm-{arm}/run/run_metadata.json"
            if not os.path.exists(mf):
                continue
            d = json.load(open(mf))
            rows[arm] = {
                "started_at": d["started_at"],
                "ended_at": d["ended_at"],
                "instance_count": d.get("instance_count"),
                "succeeded": d.get("succeeded"),
                "failed": d.get("failed"),
                "workers": d.get("workers"),
                "duration_minutes": round(
                    (ts(d["ended_at"]) - ts(d["started_at"])) / 60, 1
                ),
            }
            durations.append(rows[arm]["duration_minutes"])
        seq = sorted(rows.items(), key=lambda kv: ts(kv[1]["started_at"]))
        # Check for overlap before rounding so that a negative fraction of a
        # second cannot be mistaken for a gap of zero.
        raw_gaps = [
            ts(b["started_at"]) - ts(a["ended_at"])
            for (_, a), (_, b) in zip(seq, seq[1:])
        ]
        gaps = [round(gap) for gap in raw_gaps]
        max_gap = max(gaps) if gaps else None
        out[host] = {
            "arms": rows,
            "arm_order": [a for a, _ in seq],
            "inter_arm_gap_seconds": gaps,
            "max_gap_seconds": max_gap,
            # With fewer than two arms, there is no gap to judge.
            "contiguous": min(raw_gaps) >= 0 and max_gap <= 1800
            if max_gap is not None
            else None,
        }
    return {
        "by_host": out,
        "arm_duration_minutes_range": [min(durations), max(durations)]
        if durations
        else None,
    }


def model_aliases(runs, hosts_map):
    """Distinct model aliases each host's sweep recorded, in first-seen order.

    A single-attempt sweep records one; a host re-run against a different alias
    records several in the append log. Returning the whole sequence -- not just
    the last line -- lets provenance and the gates surface an intra-host
    divergence instead of silently adopting whichever attempt wrote last. Hosts
    with no recorded alias are omitted so a missing reading reads as incomplete.
    """
    out = {}
    for host, hdir in hosts_map.items():
        path = f"{runs}/{hdir}/out/repeat-{REPEAT}/sweep-summary.txt"
        seen = []
        if os.path.exists(path):
            for line in open(path, errors="ignore"):
                match = re.search(r"model_alias=(\S+)", line)
                if match and match.group(1) not in seen:
                    seen.append(match.group(1))
        if seen:
            out[host] = seen
    return out


def gates(runs, hosts_map, aliases):
    """Validity gates whose failure voids a run rather than degrading it."""
    out = {}
    for host, hdir in hosts_map.items():
        host_aliases = aliases.get(host) or []
        alias_field = (
            host_aliases[0] if len(host_aliases) == 1 else (host_aliases or None)
        )
        h = {"model_alias": alias_field}
        for key, rel in (
            ("reference_toolchain", "logs/headroom_toolchain.txt"),
            ("rtk_commit", "logs/rtk_commit.txt"),
        ):
            p = f"{runs}/{hdir}/{rel}"
            if os.path.exists(p):
                h[key] = open(p).read().strip()
        for when in ("before", "after"):
            mf = f"{runs}/{hdir}/out/repeat-{REPEAT}/model-created.{when}.json"
            if not os.path.exists(mf):
                continue
            entries = json.load(open(mf)).get("data", [])
            matched = [
                entry for entry in entries if entry.get("id") in set(host_aliases)
            ]
            h[f"model_created_{when}"] = matched[0].get("created") if matched else None
        # The rolling alias can be repointed mid-run, which would make earlier
        # and later instances incomparable with no other visible symptom. When
        # either reading is missing the guard cannot speak: report null, not the
        # vacuous True that `None == None` yields -- a missing pair is the very
        # case remote_run.sh treats as fatal, so the analysis must not silently
        # certify it as stable.
        before, after = h.get("model_created_before"), h.get("model_created_after")
        h["model_created_stable"] = (
            (before == after) if before is not None and after is not None else None
        )
        out[host] = h
    return out


def self_report(runs, hosts_map, clean=None):
    """Agent self-reported completion. NOT a solve rate: the dataset's own tests
    were never run, so this is harness liveness only."""
    out = {}
    for a in ARMS:
        n = s = p = 0
        for host in hosts_map:
            _, res = load_arm(
                runs, hosts_map, host, a, allow_missing_report=_allow_missing_report(clean, host, a)
            )
            for o in res.values():
                n += 1
                s += bool(o.get("success"))
                p += bool(o.get("patch_produced"))
        out[a] = {
            "instances": n,
            "success_self_report": s,
            "patch_produced_self_report": p,
        }
    return out


# Design facts transcribed from assets/configs, assets/scripts and the harness
# README, so the JSON carries the method next to the numbers.
DESIGN = {
    "arm_definitions": {
        "a": {
            "role": "baseline / reference point",
            "config": "arm-a-baseline.json",
            "runner_flag": None,
            "proxy_port": None,
            "proxy_flags": [],
            "executed": True,
        },
        "b": {
            "role": "tokenless, component under test (hook plugin)",
            "config": "arm-b-tokenless.json",
            "runner_flag": "--tokenless",
            "proxy_port": None,
            "proxy_flags": [],
            "executed": True,
        },
        "c": {
            "role": "the reference, defaults (context-engine)",
            "config": "arm-c-headroom-default.json",
            "runner_flag": "--headroom",
            "proxy_port": 8801,
            "proxy_flags": [],
            "executed": True,
        },
        "d": {
            "role": "the reference + tool-result interception",
            "config": "arm-d-headroom-tool-results.json",
            "runner_flag": "--headroom",
            "proxy_port": 8802,
            "proxy_flags": ["--intercept-tool-results"],
            "executed": True,
        },
        "e": {
            "role": "the reference + code-aware",
            "config": "arm-e-headroom-code-aware.json",
            "runner_flag": "--headroom",
            "proxy_port": 8803,
            "proxy_flags": ["--code-aware"],
            "executed": False,
        },
        "f": {
            "role": "the reference + cache mode",
            "config": "arm-f-headroom-cache.json",
            "runner_flag": "--headroom",
            "proxy_port": 8804,
            "proxy_flags": ["--mode", "cache"],
            "executed": False,
        },
    },
    "intervention_layers": {
        "tokenless": "hook plugin (activation.onCapabilities=[hook]); rewrites tool "
        "results at the context tail, leaving the cached prefix intact",
        "reference": "kind=context-engine; takes over the whole context pipeline and "
        "additionally exposes the headroom_retrieve tool",
    },
    "shared_config": None,
    "instance_selection": {
        "list": "assets/instances/n48-all.txt",
        "method": "deterministic equal-interval traversal of the corpus sorted by "
        "prompt byte size; no random seed",
        "cost_driver": "docker image cost scales with families (repo x version), not "
        "with instance count",
        "options_considered": [
            {
                "instances": 227,
                "families": 58,
                "image_gb": 159,
                "agent_runs": 908,
                "slowest_host": "~15h for downloads alone",
                "chosen": False,
            },
            {
                "instances": 48,
                "families": 23,
                "image_gb": 53,
                "agent_runs": 192,
                "slowest_host": "~8h",
                "chosen": True,
            },
            {
                "instances": 64,
                "families": 30,
                "image_gb": 70,
                "agent_runs": 256,
                "slowest_host": "~10h",
                "chosen": False,
            },
            {
                "instances": 96,
                "families": 39,
                "image_gb": 93,
                "agent_runs": 384,
                "slowest_host": "~15h",
                "chosen": False,
            },
        ],
    },
    "sharding": {
        "shards": 4,
        "instances_per_shard": 12,
        "arms_per_host": ARMS,
        "rationale": "pairing is within an instance, so an instance must meet all of "
        "its arms on one machine; the host then cancels in the difference",
        "partition_check": "remote_fleet.sh: no instance in two shards, union equals "
        "n48-all.txt",
    },
    "invocation": None,
    "acceptance_checks": [
        "'plugin not found' absent from the run log (else the arm degraded to baseline)",
        "PER_CASE_PROMPT_SKIPPED absent",
        "CUSTOM_PROMPT_LOADED count equals the instance count (positive check)",
        "OPENCLAW_HEADROOM_NO_PROXY_TRAFFIC absent for reference arms",
        "arm D proven by a populated HEADROOM_BINARIES_CACHE, since the flag is "
        "invisible to the banner and to /stats",
    ],
}


def shared_configuration(config_dir):
    """从本次指定的配置快照读取共享字段，拒绝配置之间的分歧。"""
    values = []
    paths = sorted(glob_under(config_dir, "arm-*.json"))
    required = {DESIGN["arm_definitions"][arm]["config"] for arm in ARMS}
    missing = required - {os.path.basename(path) for path in paths}
    if missing:
        raise SystemExit(
            f"configuration snapshot is missing executed arms: {sorted(missing)}"
        )
    for path in paths:
        with open(path, encoding="utf-8") as config_file:
            config = json.load(config_file)
        primary = config["agents"]["defaults"]["model"]["primary"]
        provider_id, model_id = primary.split("/", 1)
        provider = config["models"]["providers"][provider_id]
        model = next(item for item in provider["models"] if item["id"] == model_id)
        values.append(
            {
                "provider": provider_id,
                "model": model_id,
                "api": provider["api"],
                "context_window": model.get("contextWindow"),
                "max_tokens": model.get("maxTokens"),
                "context_window_authored": model.get("contextWindow") is not None,
                "reasoning": model.get("reasoning"),
                "provider_timeout_seconds": provider.get("timeoutSeconds"),
                "plugins_slots_memory": config.get("plugins", {})
                .get("slots", {})
                .get("memory"),
            }
        )
    if not values or any(value != values[0] for value in values):
        raise SystemExit(
            f"arm configs missing or disagree on shared configuration: {config_dir}"
        )
    return values[0]


def invocation_facts(runs, hosts_map):
    """缺失的历史运行参数留空，不用当前脚本默认值回填。"""
    by_host = {}
    for host, hdir in hosts_map.items():
        path = f"{runs}/{hdir}/out/repeat-{REPEAT}/sweep-summary.txt"
        records = []
        with open(path, encoding="utf-8") as summary:
            for line in summary:
                match = re.search(
                    r"runtime workers=(\d+) timeout=(\d+) pull_registry=([^ ]+)", line
                )
                if match:
                    records.append(
                        {
                            "workers": int(match[1]),
                            "timeout_seconds": int(match[2]),
                            "pull_registry": match[3].strip(),
                        }
                    )
        by_host[host] = records or None
    return {
        "repeat": REPEAT,
        "observed_by_host": by_host,
        "incomplete": any(value is None for value in by_host.values()),
    }


def provenance(runs, hosts_map, aliases):
    """Provenance read from the run tree, never hardcoded.

    Any field that cannot be recovered from every host is left null (or a list
    when hosts disagree) and ``incomplete`` is set, so a partial run tree cannot
    inherit identity from an earlier campaign.
    """

    def collapse(per_host):
        # per_host maps a host to the distinct values seen in its append log. A
        # value is complete only when every host reported exactly one and they
        # all agree; an intra-host divergence (a host with >1 value from a
        # re-run) or a cross-host divergence both surface as the sorted list and
        # force incomplete, so the report never claims one identity for a tree
        # that actually holds several.
        all_values = sorted({v for values in per_host.values() for v in values})
        every_present = set(per_host) == set(hosts_map) and all(
            per_host.get(h) for h in hosts_map
        )
        every_single = bool(per_host) and all(
            len(values) == 1 for values in per_host.values()
        )
        complete = every_present and every_single and len(all_values) == 1
        value = all_values[0] if len(all_values) == 1 else (all_values or None)
        return value, complete

    def add(store, host, value):
        if value:
            seq = store.setdefault(host, [])
            if value not in seq:
                seq.append(value)

    revisions = {}
    plugin_versions = {"tokenless": {}, "headroom": {}}
    bundle_hashes = {
        "tokenless_bundle_sha256": ("logs/tokenless_dist.sha256", {}),
        "reference_bundle_sha256": ("logs/headroom_dist.sha256", {}),
    }
    for host, hdir in hosts_map.items():
        summary = f"{runs}/{hdir}/out/repeat-{REPEAT}/sweep-summary.txt"
        if os.path.exists(summary):
            for line in open(summary, errors="ignore"):
                match = re.search(r"revision=(\S+)", line)
                if match and match.group(1) != "unknown":
                    add(revisions, host, match.group(1))

        plugins = f"{runs}/{hdir}/logs/plugins_list.log"
        if os.path.exists(plugins):
            for line in open(plugins, errors="ignore"):
                version = re.search(r"(\d+\.\d+\.\d+)", line)
                if not version:
                    continue
                low = line.lower()
                for name in plugin_versions:
                    if name in low:
                        add(plugin_versions[name], host, version.group(1))

        for _, (rel, store) in bundle_hashes.items():
            path = f"{runs}/{hdir}/{rel}"
            if os.path.exists(path):
                text = open(path).read().strip().split()
                # Accept only a well-formed digest. A failed sha256sum can leave
                # its error text in the file; a fabricated fingerprint is worse
                # than a null, so a non-hash is dropped and reads as incomplete.
                if text and re.fullmatch(r"[0-9a-f]{64}", text[0]):
                    add(store, host, text[0])

    anolisa_commit, revision_complete = collapse(revisions)
    tokenless_plugin, tokenless_version_complete = collapse(
        plugin_versions["tokenless"]
    )
    reference_plugin, reference_version_complete = collapse(plugin_versions["headroom"])
    model_alias, alias_complete = collapse(aliases)
    tokenless_hash, tokenless_hash_complete = collapse(
        bundle_hashes["tokenless_bundle_sha256"][1]
    )
    reference_hash, reference_hash_complete = collapse(
        bundle_hashes["reference_bundle_sha256"][1]
    )

    cleanup_by_host = {}
    for host, hdir in hosts_map.items():
        cleanup_path = f"{runs}/{hdir}/logs/cleanup.provenance"
        if os.path.isfile(cleanup_path):
            with open(cleanup_path, encoding="utf-8") as cleanup_file:
                cleanup_by_host[host] = cleanup_file.read().splitlines()
        else:
            cleanup_by_host[host] = None
    cleanup_incomplete = False
    if REPEAT > 1:
        for lines in cleanup_by_host.values():
            for phase in ("pre", "post"):
                matching = [
                    line
                    for line in (lines or [])
                    if f"repeat={REPEAT} phase={phase} " in line
                ]
                if not matching or "outcome=completed" not in matching[-1]:
                    cleanup_incomplete = True
    prov = {
        "cleanup_incomplete": cleanup_incomplete,
        "cleanup_by_host": cleanup_by_host,
        "anolisa_commit": anolisa_commit,
        "tokenless_plugin": tokenless_plugin,
        "reference_plugin": reference_plugin,
        "tokenless_bundle_sha256": tokenless_hash,
        "reference_bundle_sha256": reference_hash,
        "model_alias": model_alias,
    }
    prov["incomplete"] = not all(
        (
            revision_complete,
            tokenless_version_complete,
            reference_version_complete,
            tokenless_hash_complete,
            reference_hash_complete,
            alias_complete,
            not cleanup_incomplete,
        )
    )
    return prov


def report_date(runs, hosts_map):
    """The run's own date (UTC, YYYY-MM-DD) from the latest arm run_metadata.

    Falls back to the analysis time when no metadata is present, so the field is
    never a stale constant.
    """
    latest = None
    for hdir in hosts_map.values():
        for mf in glob_under(
            f"{runs}/{hdir}/out/repeat-{REPEAT}", "arm-[a-z]/run/run_metadata.json"
        ):
            try:
                ended = json.load(open(mf)).get("ended_at")
            except Exception:  # noqa: BLE001
                continue
            if ended and (latest is None or ended > latest):
                latest = ended
    return latest[:10] if latest else datetime.now(timezone.utc).date().isoformat()


def instance_count(runs, hosts_map):
    """Distinct instance ids measured across all hosts, from the arm result docs."""
    ids = set()
    for host in hosts_map:
        for a in ARMS:
            for f in glob_under(arm_dir(runs, hosts_map, host, a), "run/results/*.json"):
                try:
                    ids.add(json.load(open(f))["instance_id"])
                except Exception:  # noqa: BLE001
                    continue
    return len(ids)


def main():
    global REPEAT, ARMS
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--runs", default=f"{L4}/runs", help="run tree root (default: L4 runs/)"
    )
    ap.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="which out/repeat-N tree to analyse (default: 1)",
    )
    ap.add_argument(
        "--configs-dir",
        default=f"{L4}/assets/configs",
        help="arm configuration snapshot matching the measured revision",
    )
    ap.add_argument("-o", "--out", default=f"{L4}/reports/report.json")
    args = ap.parse_args()
    REPEAT = args.repeat

    hosts_map = hosts(args.runs)
    # Analyse whatever arms are on disk, not a hardcoded a,b,c,d, so a wider sweep
    # is never silently narrowed. Fall back to the default only when no arm tree
    # exists yet (an empty run tree still yields an honest, empty report).
    discovered = discover_arms(args.runs, hosts_map)
    if discovered:
        ARMS = discovered
    unknown = [a for a in ARMS if a not in DESIGN["arm_definitions"]]
    if unknown:
        raise SystemExit(f"run tree contains unknown arms: {unknown}")
    if "a" not in ARMS:
        raise SystemExit(
            "run tree has no baseline arm a; paired comparisons are undefined"
        )
    for arm, definition in DESIGN["arm_definitions"].items():
        definition["executed"] = arm in ARMS
    DESIGN["sharding"]["arms_per_host"] = ARMS
    targets = [a for a in ARMS if a != "a"]
    clean = guard_clean(args.runs, hosts_map, REPEAT)
    aliases = model_aliases(args.runs, hosts_map)
    shared = shared_configuration(args.configs_dir)
    observed_aliases = {alias for values in aliases.values() for alias in values}
    if observed_aliases and observed_aliases != {shared["model"]}:
        raise SystemExit(
            "run model does not match the supplied arm configuration; use --configs-dir for its original snapshot"
        )
    DESIGN["shared_config"] = shared
    DESIGN["invocation"] = invocation_facts(args.runs, hosts_map)
    prov = provenance(args.runs, hosts_map, aliases)
    n_instances = instance_count(args.runs, hosts_map)
    doc = {
        "schema_version": 1,
        "layer": "L4-end-to-end",
        "report": "v1",
        # Recomputed from the run tree, never a constant: a stale date/platform/
        # provenance/headline is exactly the drift this file exists to prevent.
        "date": report_date(args.runs, hosts_map),
        "repeat": REPEAT,
        "arms_analysed": ARMS,
        "platform": f"linux/x86_64; {len(hosts_map)} host(s); "
        f"N={n_instances} distinct instances; repeat {REPEAT}",
        "provenance": prov,
        # The prose headline lives in the markdown report; this file is data-only
        # and must not carry a cached conclusion that can outlive its numbers.
        "headline": None,
        "solve_rate": "NOT_EVALUATED: dataset tests not run; only agent self-report exists",
        "design": DESIGN,
        "guard_clean_map": clean,
        "prompt_corpus": prompt_corpus(args.runs, hosts_map),
        "prompt_guidance": prompt_guidance(args.runs, hosts_map),
        "validity_gates": gates(args.runs, hosts_map, aliases),
        "run_integrity": run_integrity(args.runs, hosts_map),
        "totals_by_arm": totals(args.runs, hosts_map, clean),
        "reference_proxy_activation": proxy(args.runs, hosts_map),
        "tokenless_activation_by_host": tokenless_activation(args.runs, hosts_map),
        "agent_self_report_only_not_solve_rate": self_report(args.runs, hosts_map, clean),
        "paired_prompt_tokens": {
            "method": "target/baseline per-instance ratio; "
            f"{BOOTSTRAP_REPS}-sample bootstrap median CI (seed {BOOTSTRAP_SEED}); "
            "instances kept only where both arms succeeded, produced a patch, "
            "and returned rc in {0, None}",
            **paired_pools(args.runs, hosts_map, clean, targets),
        },
    }
    os.makedirs(os.path.dirname(args.out) or os.curdir, exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
