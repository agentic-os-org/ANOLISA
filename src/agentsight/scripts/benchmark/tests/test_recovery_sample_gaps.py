"""Missing observations cannot establish uninterrupted recovery."""

import gzip
import json
from pathlib import Path

import pytest
from test_campaign_evidence import campaign_evidence, summary, thresholds


@pytest.mark.parametrize("compressed", [False, True])
def test_empty_request_seconds_break_recovery(tmp_path: Path, compressed: bool) -> None:
    run_path = tmp_path / "run-result.json"
    measurement = tmp_path / "measurement"
    measurement.mkdir()
    path = measurement / ("k6.jsonl.gz" if compressed else "k6.jsonl")
    rows = [
        {"metric": "benchmark_requests", "data": {"time": second, "value": 10}}
        for second in (0, 2, 4, 6)
    ]
    opener = gzip.open if compressed else open
    with opener(path, "wt", encoding="utf-8") as handle:
        handle.write("\n".join(json.dumps(row) for row in rows))
    samples = campaign_evidence.load_samples(run_path)["effective_qps"]
    assert campaign_evidence.continuous_recovery(samples, 10, 0.1, 4, higher_is_better=True) is None


def test_contiguous_request_seconds_keep_original_result(tmp_path: Path) -> None:
    measurement = tmp_path / "measurement"
    measurement.mkdir()
    rows = [
        {"metric": "benchmark_requests", "data": {"time": second, "value": 10}}
        for second in range(5)
    ]
    (measurement / "k6.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    samples = campaign_evidence.load_samples(tmp_path / "run-result.json")["effective_qps"]
    assert campaign_evidence.continuous_recovery(samples, 10, 0.1, 4, higher_is_better=True) == 0


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize(
    ("gap", "last_second", "expected_start", "verdict"),
    [
        (None, 13, 9, "PASS"),
        ("both", 11, None, "INCONCLUSIVE"),
        ("both", 13, 11, "FAIL"),
        ("benchmark_latency", 13, 11, "FAIL"),
    ],
)
def test_latency_recovery_requires_consecutive_seconds(
    tmp_path: Path,
    compressed: bool,
    gap: str | None,
    last_second: int,
    expected_start: int | None,
    verdict: str,
) -> None:
    measurement = tmp_path / "measurement"
    measurement.mkdir()
    path = measurement / ("k6.jsonl.gz" if compressed else "k6.jsonl")
    opener = gzip.open if compressed else open
    # QPS recovers immediately. Latency first meets its target at second 9.
    with opener(path, "wt", encoding="utf-8") as handle:
        for second in range(last_second + 1):
            for metric, value in (
                ("benchmark_requests", 2),
                ("benchmark_latency", 20 if second < 9 else 10),
            ):
                if second == 10 and gap in ("both", metric):
                    continue
                point = {"metric": metric, "data": {"time": second, "value": value}}
                handle.write(json.dumps(point) + "\n")
    (measurement / "metrics.csv").write_text(
        "timestamp,rss_mb\n0,100\n2,100\n", encoding="utf-8"
    )
    phases = {
        label: (
            tmp_path / "run-result.json",
            {
                "summary": summary(),
                "evaluation": {"verdict": "PASS"},
                "started_at_unix": 0,
            },
        )
        for label in campaign_evidence.RECOVERY_PHASES
    }
    outcome = campaign_evidence.recovery_outcome(
        phases, {"tolerance_ratio": 0.1, "recovery_window_seconds": 2}, thresholds()
    )
    assert outcome["seconds"] == {
        "effective_qps": 0,
        "latency_p99_ms": expected_start,
        "rss_mb": 0,
    }
    assert outcome["verdict"] == verdict
    assert outcome["missing"] == (
        ["latency_p99_ms"] if verdict == "INCONCLUSIVE" else []
    )
    assert outcome["failed"] == (["latency_p99_ms"] if verdict == "FAIL" else [])


def test_long_gap_uses_bounded_zero_evidence(tmp_path: Path) -> None:
    measurement = tmp_path / "measurement"
    measurement.mkdir()
    (measurement / "k6.jsonl").write_text(
        "\n".join(
            json.dumps({"metric": metric, "data": {"time": second, "value": 10}})
            for second in (0, 1000000000)
            for metric in ("benchmark_requests", "benchmark_latency")
        )
    )
    samples = campaign_evidence.load_samples(tmp_path / "run-result.json")
    assert len(samples["effective_qps"]) == len(samples["latency_p99_ms"]) == 3
    assert samples["effective_qps"][1] == (1.0, 0.0)
    assert samples["latency_p99_ms"][1] == (1.0, None)
