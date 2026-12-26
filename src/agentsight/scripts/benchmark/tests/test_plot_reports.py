"""Regression tests for the benchmark HTML report renderers."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

SINGLE_RUN = Path(__file__).parents[1] / "single_run"
REPO = Path(__file__).parents[5]
sys.path.insert(0, str(SINGLE_RUN))


def test_report_scripts_compile_on_runtime_interpreter() -> None:
    """Catch syntax that the CI-pinned Python rejects before rendering runs."""
    for name in ("plot_metrics.py", "plot_ab_comparison.py"):
        path = SINGLE_RUN / name
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_warmup_slope_excludes_future_samples() -> None:
    from plot_metrics import warmup_slope

    times = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    values = [100.0, 100.0, 100.0, 100.0, 100.0, 200.0]
    _, rolling_times, rolling_values = warmup_slope(times, values, 0.0, 2.0)
    at_two = dict(zip(rolling_times, rolling_values))[2.0]
    assert at_two == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize(("warmup", "has_trend"), [(3, True), (19, False)])
def test_rss_trend_uses_full_post_warmup_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warmup: int, has_trend: bool
) -> None:
    import plot_metrics

    rss = [
        40, 20, 26, 26, 26, 26, 26, 23, 28, 26,
        26, 26, 26, 26, 27, 26, 26, 50, 26, 26,
    ]
    metrics = tmp_path / "metrics.csv"
    metrics.write_text(
        "monotonic_timestamp,rss_mb\n"
        + "".join(f"{time},{value}\n" for time, value in enumerate(rss)),
        encoding="utf-8",
    )
    output = tmp_path / "metrics-report.html"
    trends = []
    for max_points in (2, len(rss)):
        argv = [
            "plot_metrics.py", str(metrics), "--output", str(output),
            "--max-points", str(max_points), "--warmup-seconds", str(warmup),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        plot_metrics.render(plot_metrics.parse_args())
        html = output.read_text(encoding="utf-8")
        trends.append(re.findall(r'<line class="trend"[^>]*>', html))

    assert trends[0] == trends[1]
    assert len(trends[0]) == int(has_trend)


def test_align_series_handles_unequal_and_irregular_timelines() -> None:
    from plot_ab_comparison import align_series

    grid, base, opt = align_series([0, 1, 2], [10, 20, 30], [0, 2], [100, 300])
    assert grid == [0, 1, 2]
    assert base == [10, 20, 30]
    assert opt == [100, 200, 300]

    grid, base, opt = align_series([0, 2], [100, 200], [0, 1, 2], [10, 20, 30])
    assert grid == [0, 1, 2]
    assert base == [100, 150, 200]
    assert opt == [10, 20, 30]

    grid, base, opt = align_series([0, 2, 5], [10, 30, 60], [1, 4], [20, 50])
    assert grid == [0, 1, 2, 4, 5]
    assert base == [10, 20, 30, 50, 60]
    assert opt == [None, 20, 30, 50, None]


def test_make_chart_handles_unequal_timelines() -> None:
    from plot_ab_comparison import make_chart

    baseline = {
        "metrics": {
            "times": [0, 1, 2],
            "columns": {"rss_mb": [100.0, 110.0, 120.0]},
        }
    }
    optimized = {
        "metrics": {
            "times": [0, 2],
            "columns": {"rss_mb": [90.0, 95.0]},
        }
    }
    svg = make_chart("ab-rss", "RSS", baseline, optimized, "rss_mb", "MiB", 350.0, 0.0, 700)
    assert "<svg" in svg


def test_chart_honors_the_point_budget_for_all_series() -> None:
    from plot_metrics import PlotSeries, build_chart

    times = [float(index) for index in range(2800)]
    baseline = times.copy()
    optimized = times.copy()
    baseline[1000], baseline[1520] = 50_000.0, -50_000.0
    optimized[500], optimized[2200] = -40_000.0, 40_000.0
    plots = [
        PlotSeries("Baseline", "MiB", "blue", "--series-1", baseline),
        PlotSeries("Optimized", "MiB", "green", "--series-2", optimized),
    ]

    _, chart = build_chart("rss", "RSS", times, plots, None, False, 700)

    assert len(chart["t"]) <= 700
    assert chart["t"][0] == times[0]
    assert chart["t"][-1] == times[-1]
    for reduced, original in zip(chart["series"], (baseline, optimized)):
        assert len(reduced["v"]) == len(chart["t"])
        assert min(reduced["v"]) == min(original)
        assert max(reduced["v"]) == max(original)


@pytest.mark.parametrize(
    ("budget", "expected"), [(1, [5]), (2, [0, 5]), (3, [0, 2, 5])]
)
def test_downsample_preserves_timeline_coverage_for_small_budgets(
    budget: int, expected: list[int]
) -> None:
    from plot_metrics import downsample

    times = [float(index) for index in range(6)]
    assert downsample(times, [times, times[::-1]], budget) == expected


@pytest.mark.parametrize(
    ("key", "opt", "expected"),
    [
        ("drop_rate", 10.0, "轻微退化"),
        ("drop_rate", -1.0, "改善"),
        ("drop_rate", 0.0, "持平"),
        ("qps", 10.0, "改善"),
        ("qps", -1.0, "轻微退化"),
        ("qps", 0.0, "持平"),
    ],
)
def test_zero_baseline_verdict_uses_direction(key: str, opt: float, expected: str) -> None:
    from plot_ab_comparison import delta_and_verdict

    assert delta_and_verdict(key, 0.0, opt)[1] == expected


def test_ci_artifact_contract() -> None:
    from check_resource_limits import EXPECTED_SETTINGS

    workflow = (REPO / ".github/workflows/ci-agentsight.yaml").read_text(encoding="utf-8")
    assert "run/metrics-report.html" in workflow
    assert "Warn on missing resource HTML report" in workflow
    assert "::warning::resource HTML report missing" in workflow
    assert "if-no-files-found: warn" in workflow
    assert (
        "RESOURCE_OUTPUT: /tmp/agentsight-resource-"
        "${{ github.run_id }}-${{ github.run_attempt }}" in workflow
    )
    assert (
        "RESOURCE_DIAGNOSTICS: /tmp/agentsight-resource-log-tails-"
        "${{ github.run_id }}-${{ github.run_attempt }}" in workflow
    )
    assert 'echo "RESOURCE_OUTPUT=$RUNNER_TEMP' not in workflow
    resource_job = workflow.split("  test-agentsight-resource:\n", 1)[1]
    assert "group: ${{ github.repository }}-agentsight-resource-kernel66" in resource_job
    assert "cancel-in-progress: false" in resource_job
    assert f"--duration {EXPECTED_SETTINGS['duration']}" in resource_job
    assert (
        f"--cpu-budget-percent {EXPECTED_SETTINGS['cpu_budget_percent']}"
        in resource_job
    )


def write_ab_run(root: Path, label: str, cpu: float) -> Path:
    directory = root / label
    directory.mkdir(parents=True)
    (directory / "run-summary.json").write_text(
        json.dumps(
            {
                "resources": {
                    "cpu_pct": {"avg": cpu, "p95": cpu, "max": cpu},
                    "rss_mb": {"avg": 100.0, "max": 100.0},
                    "file_descriptors": {"slope_per_hour": 0.0},
                    "threads": {"slope_per_hour": 0.0},
                },
                "latency_ms": {"p99": 0.0},
                "effective_qps": 100.0,
                "tokens_per_second": {"generated": 100.0},
                "drop_rate": 0.0,
            }
        )
    )
    (directory / "report.json").write_text(
        json.dumps(
            {
                "admitted_completeness": 1.0,
                "completeness_ratio": 1.0,
                "token_accuracy": 1.0,
            }
        )
    )
    (directory / "metrics.csv").write_text(
        "monotonic_timestamp,rss_mb,cpu_pct\n0,100,10\n1,100,10\n"
    )
    return directory


def render_ab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, summary: dict | None
) -> str:
    import plot_ab_comparison

    baseline = write_ab_run(tmp_path, "before", 0.666)
    optimized = write_ab_run(tmp_path, "after", 0.333)
    output = tmp_path / "ab-comparison.html"
    argv = [
        "plot_ab_comparison.py",
        "--baseline-dir",
        str(baseline),
        "--optimized-dir",
        str(optimized),
        "--output",
        str(output),
        "--warmup-seconds",
        "0",
        "--slope-window-seconds",
        "1",
        "--rss-gate-mib",
        "300",
        "--rss-average-gate-mib",
        "265",
    ]
    if summary is not None:
        path = tmp_path / "resource-summary.json"
        path.write_text(json.dumps(summary))
        argv.extend(["--resource-summary", str(path)])
    monkeypatch.setattr(sys, "argv", argv)
    plot_ab_comparison.render(plot_ab_comparison.parse_args())
    return output.read_text(encoding="utf-8")


def test_ab_draws_ci_gate_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = render_ab(tmp_path, monkeypatch, None)
    assert "门禁均值 265 MiB" in html
    assert "门禁峰值 300 MiB" in html
    assert "safety-stop 350 MiB" in html
    assert "资源门禁：平均 CPU 25%" in html
    assert "P95/峰值 CPU 为诊断指标" in html


def test_ab_uses_authoritative_resource_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = render_ab(
        tmp_path,
        monkeypatch,
        {
            "valid": True,
            "comparison_order": ["before", "after"],
            "runs": {
                "before": {
                    "rss_peak_mib": 100.0,
                    "rss_average_mib": 90.0,
                    "cpu_average_pct": 0.5000267,
                    "cpu_p95_pct": 0.5,
                },
                "after": {
                    "rss_peak_mib": 36.8,
                    "rss_average_mib": 36.8,
                    "cpu_average_pct": 0.4989570,
                    "cpu_p95_pct": 0.5,
                },
            },
        },
    )
    assert 'data-validity="valid"' in html
    assert "-0.2%" in html
    assert "-50.0%" not in html


def test_ab_invalid_summary_suppresses_improvement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = render_ab(
        tmp_path,
        monkeypatch,
        {
            "valid": False,
            "comparison_order": ["before", "after"],
            "runs": {
                "before": {"rss_peak_mib": 100.0, "cpu_average_pct": 0.666},
                "after": {"rss_peak_mib": 36.8, "cpu_average_pct": 0.333},
            },
        },
    )
    assert 'data-validity="invalid"' in html
    assert "INVALID" in html
    assert 'class="delta-good"' not in html
    assert ">改善<" not in html
    assert "N/A (invalid)" in html


def test_ab_missing_summary_is_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = render_ab(tmp_path, monkeypatch, None)
    assert 'data-validity="unknown"' in html
    assert 'class="delta-good"' not in html


def test_run_sh_passes_metrics_args_to_validator() -> None:
    script = (SINGLE_RUN / "run.sh").read_text(encoding="utf-8")
    block = script.split("start_validator()", 1)[1].split("\n}", 1)[0]
    assert "--metrics-file" in block
    assert "--metrics-baseline" in block
    assert "internal-metrics-baseline.prom" in block


@pytest.mark.parametrize(
    ("times", "expected_times"),
    [
        ([0.0, 1.0, 1.0, 2.0, 3.0], [1.0, 1.0, 2.0]),
        ([2.0, 3.0, 0.0, 1.0, 1.0], [2.0, 1.0, 1.0]),
    ],
)
def test_rolling_rss_slope_keeps_both_window_boundaries(
    times: list[float], expected_times: list[float]
) -> None:
    from plot_metrics import warmup_slope

    values = [100.0 + 3.0 * time for time in times]
    _, rolling_times, slopes = warmup_slope(times, values, 0.0, 1.0)

    assert rolling_times == expected_times
    assert slopes == pytest.approx([10800.0, 10800.0, 10800.0])


def test_duplicate_times_use_one_reading_for_both_adjacent_segments():
    from plot_ab_comparison import align_series

    grid, base, opt = align_series([0, 1, 1, 2], [0, 80, 20, 40], [0.5, 1.5], [10, 30])
    assert grid == [0, 0.5, 1, 1.5, 2]
    assert base == [0, 10, 20, 30, 40]
    assert opt == [None, 10, 20, 30, None]


def _render_metrics(tmp_path: Path, metrics_text: str, extra: dict[str, str] | None = None) -> str:
    import plot_metrics

    metrics = tmp_path / "metrics.csv"
    metrics.write_text(metrics_text, encoding="utf-8")
    for name, content in (extra or {}).items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    output = tmp_path / "metrics-report.html"
    argv = ["plot_metrics.py", str(metrics), "--output", str(output)]
    original = sys.argv
    sys.argv = argv
    try:
        plot_metrics.render(plot_metrics.parse_args())
    finally:
        sys.argv = original
    return output.read_text(encoding="utf-8")


def _kpi_html(report: str, label: str) -> str:
    start = report.index(f'<div class="label">{label}</div>')
    end = report.index("</div></div>", start)
    return report[start:end]


@pytest.mark.parametrize(
    ("samples", "value", "status", "status_label"),
    [
        ("1,1,1", "存活", "status-good", "正常"),
        ("1,1,0", "未存活", "status-critical", "检查日志"),
        ("1,0,1", "未存活", "status-critical", "检查日志"),
    ],
)
def test_process_kpi_requires_every_alive_sample(
    tmp_path: Path, samples: str, value: str, status: str, status_label: str
) -> None:
    rows = "".join(
        f"{index},{alive},20\n" for index, alive in enumerate(samples.split(","))
    )
    report = _render_metrics(
        tmp_path, "monotonic_timestamp,process_alive,rss_mb\n" + rows
    )
    block = _kpi_html(report, "进程状态")
    assert f'<div class="value">{value}</div>' in block
    assert f'<span class="status {status}">' in block
    assert f"<span>{status_label}</span>" in block


def test_process_kpi_without_liveness_evidence_is_unknown(tmp_path: Path) -> None:
    report = _render_metrics(tmp_path, "monotonic_timestamp,rss_mb\n0,20\n1,20\n")
    block = _kpi_html(report, "进程状态")
    assert '<div class="value">—</div>' in block
    assert '<span class="status status-warning">' in block
    assert "<span>未记录</span>" in block


def test_process_kpi_safety_stop_overrides_alive_samples(tmp_path: Path) -> None:
    report = _render_metrics(
        tmp_path,
        "monotonic_timestamp,process_alive,rss_mb\n0,1,20\n1,1,20\n",
        {"safety-stop.json": "{}"},
    )
    block = _kpi_html(report, "进程状态")
    assert '<div class="value">未存活</div>' in block
    assert '<span class="status status-critical">' in block
    assert "触发了安全停止" in block


def test_process_kpi_summary_takes_precedence_over_samples(tmp_path: Path) -> None:
    report = _render_metrics(
        tmp_path,
        "monotonic_timestamp,process_alive,rss_mb\n0,1,20\n1,0,20\n",
        {"run-summary.json": json.dumps({"process_survived": True})},
    )
    block = _kpi_html(report, "进程状态")
    assert '<div class="value">存活</div>' in block
    assert '<span class="status status-good">' in block


def test_resource_leak_verdict_reports_insufficient_samples() -> None:
    from plot_metrics import resource_leak_section

    html = resource_leak_section(
        {
            "resources": {
                "threads": {"first": 5, "last": 5, "max": 5, "slope_per_hour": None},
                "file_descriptors": {
                    "first": 3,
                    "last": 4,
                    "max": 4,
                    "slope_per_hour": 2.5,
                },
                "active_connections": {
                    "first": 4,
                    "last": 2,
                    "max": 4,
                    "slope_per_hour": -1.0,
                },
            }
        }
    )
    assert "<td>样本不足</td>" in html
    assert "<td>需关注</td>" in html
    assert "<td>未增长（窗口过短）</td>" in html
