# SPDX-License-Identifier: Apache-2.0
"""Model budgets for a common set of recorded SWE cases."""

from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

from swe_runner.trace_extraction.analysis import _usage_samples, analyze_trace_files
from swe_runner.trace_extraction.helpers import ExtractionError, _format_metric, _mean


def matched_usage(trace_root: str | Path, models: Sequence[str]) -> dict[str, object]:
    """Give each shared case one vote after averaging attempts within that case."""
    if len(models) < 2 or len(set(models)) != len(models) or any(not label.strip() for label in models):
        raise ExtractionError("Specify at least two distinct, nonblank model labels.")

    by_model: dict[str, dict[str, list[dict[str, str | int]]]] = {label: {} for label in models}
    rows, _ = analyze_trace_files(trace_root)
    for row in rows:
        cases = by_model.get(str(row["model"]))
        if cases is not None:
            cases.setdefault(str(row["instance_id"]), []).append(row)

    for label, cases in by_model.items():
        if not cases:
            raise ExtractionError(f"No traces for model {label!r}.")
    common = set.intersection(*(set(cases) for cases in by_model.values()))
    if not common:
        raise ExtractionError("The requested models share no cases.")

    # Match cases separately for each measurement. An unreadable step
    # count need not disqualify an otherwise comparable token budget.
    fields = ("steps", "input_tokens", "output_tokens", "total_tokens")
    sums = {field: dict.fromkeys(models, Fraction()) for field in fields}
    counts = dict.fromkeys(fields, 0)
    for case in common:
        samples = {label: _usage_samples(cases[case]) for label, cases in by_model.items()}
        for index, field in enumerate(fields):
            if all(values[index] for values in samples.values()):
                counts[field] += 1
                for label, values in samples.items():
                    sums[field][label] += _mean(values[index])

    return {
        "coverage": {
            label: {"cases": len(cases), "executions": sum(map(len, cases.values()))}
            for label, cases in by_model.items()
        },
        "common_cases": len(common),
        "metrics": {
            field: {
                "cases": count,
                "means": {
                    label: _format_metric(total / count) if count else None for label, total in sums[field].items()
                },
            }
            for field, count in counts.items()
        },
    }
