"""CPU P95 must use the shared nearest-rank percentile in every report format."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SINGLE_RUN = Path(__file__).parents[1] / "single_run"
if str(SINGLE_RUN) not in sys.path:
    sys.path.insert(0, str(SINGLE_RUN))

import benchmark_stats


@pytest.mark.parametrize(
    ("samples", "expected"),
    [
        ([10.0] * 18 + [90.0], 90.0),
        ([10.0] * 19 + [90.0], 10.0),
    ],
)
def test_plot_stats_p95_matches_shared_nearest_rank(
    samples: list[float], expected: float
) -> None:
    from plot_metrics import stats

    summary = stats([float(index) for index in range(len(samples))], samples)
    assert summary["p95"] == expected
    assert summary["p95"] == benchmark_stats.stats(samples)["p95"]


@pytest.mark.parametrize(
    ("samples", "expected_text"),
    [
        ([10.0] * 18 + [90.0], "P95 90.0 %"),
        ([10.0] * 19 + [90.0], "P95 10.0 %"),
    ],
)
def test_cpu_p95_html_matches_summary_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    samples: list[float],
    expected_text: str,
) -> None:
    import plot_metrics
    import render_report

    metrics = tmp_path / "metrics.csv"
    metrics.write_text(
        "monotonic_timestamp,cpu_pct,rss_mb\n"
        + "".join(f"{index},{value},80\n" for index, value in enumerate(samples)),
        encoding="utf-8",
    )
    summary_p95 = render_report.summarize_resources(metrics)["cpu_pct"]["p95"]
    assert summary_p95 == benchmark_stats.stats(samples)["p95"]

    output = tmp_path / "plot.html"
    monkeypatch.setattr(sys, "argv", ["plot_metrics.py", str(metrics), "--output", str(output)])
    plot_metrics.render(plot_metrics.parse_args())

    assert expected_text in output.read_text(encoding="utf-8")
