"""Regression tests for #11897: non-bool gates, corrupt artifacts, and checkpointing."""

from __future__ import annotations

import csv
import gzip
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

BENCHMARK_DIR = Path(__file__).parents[1]
sys.path.insert(0, str(BENCHMARK_DIR / "campaign"))
sys.path.insert(0, str(BENCHMARK_DIR / "single_run"))

import aggregate_report
import campaign
import campaign_evidence
import validate_results
from test_benchmark import campaign_data, complete_summary

DEEP_NESTING_DEPTH = sys.getrecursionlimit() * 50


def _deep_json_bytes(depth: int = DEEP_NESTING_DEPTH) -> bytes:
    return (b"{" + b'"a":' + (b"[" * depth) + b"0" + (b"]" * depth) + b"}")


def _recovery_thresholds() -> dict[str, float]:
    return {
        "min_throughput_ratio": 0.9,
        "min_http_success_rate": 0.99,
        "min_trace_completeness": 0.999,
        "min_token_accuracy": 1.0,
        "max_p99_ms": 100.0,
        "max_drop_rate": 0.01,
        "max_rss_mb": 200.0,
        "max_rss_slope_mb_per_hour": 10.0,
        "max_fd_slope_per_hour": 1.0,
        "max_thread_slope_per_hour": 1.0,
        "max_socket_slope_per_hour": 1.0,
        "max_recovery_seconds": 10.0,
    }


def _recovery_settings() -> dict[str, Any]:
    return {
        "tolerance_ratio": 0.1,
        "recovery_window_seconds": 2,
    }


def _write_healthy_recovery_phase_files(
    recover_dir: Path, ref_summary: dict[str, Any], start: float = 1000.0
) -> None:
    measurement = recover_dir / "measurement"
    measurement.mkdir(parents=True, exist_ok=True)
    ref_qps = float(ref_summary["effective_qps"])
    ref_p99 = float(ref_summary["latency_ms"]["p99"])
    ref_rss = float(ref_summary["resources"]["rss_mb"]["avg"])
    lines = []
    for offset in range(5):
        ts = start + offset
        lines.append(
            json.dumps(
                {
                    "metric": "benchmark_requests",
                    "data": {"time": ts, "value": ref_qps},
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "metric": "benchmark_latency",
                    "data": {"time": ts, "value": ref_p99},
                }
            )
        )
    (measurement / "k6.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    csv_lines = ["timestamp,rss_mb"]
    for offset in range(5):
        csv_lines.append(f"{start + offset},{ref_rss}")
    (measurement / "metrics.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")


def _build_recovery_phases(tmp_path: Path) -> dict[str, tuple[Path, dict[str, Any]]]:
    phases: dict[str, tuple[Path, dict[str, Any]]] = {}
    for label in ("stable", "overload", "recover"):
        phase_dir = tmp_path / "runs" / "recovery" / "baseline" / label / "rep-1"
        phase_dir.mkdir(parents=True, exist_ok=True)
        run_path = phase_dir / "run-result.json"
        run_obj: dict[str, Any] = {
            "scenario": "recovery",
            "version": "baseline",
            "label": label,
            "repetition": 1,
            "started_at_unix": 1000.0,
            "ended_at_unix": 1010.0,
            "summary": complete_summary(),
            "evaluation": {"verdict": "PASS"},
        }
        run_path.write_text(json.dumps(run_obj), encoding="utf-8")
        phases[label] = (run_path, run_obj)
    _write_healthy_recovery_phase_files(
        phases["recover"][0].parent, phases["stable"][1]["summary"], start=1000.0
    )
    return phases


def _write_valid_fault_results(run_dir: Path, reps: int = 2) -> Path:
    measurement = run_dir / "measurement"
    measurement.mkdir(parents=True, exist_ok=True)
    path = measurement / "fault-results.json"
    payload = {
        "server_healthy_after": True,
        "process_alive_before": True,
        "process_alive_after": True,
        "sse_truncation_verified": True,
        "outcomes": {
            name: {"400": reps} for name in sorted(campaign_evidence.FAULT_CASES)
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Defect 1: non-bool lifecycle gates in recovery_outcome() and fault_outcome()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
@pytest.mark.parametrize("non_bool", [1, 0, "true"])
def test_recovery_outcome_marks_non_bool_lifecycle_gates_inconclusive(
    tmp_path: Path, field: str, non_bool: Any
) -> None:
    phases = _build_recovery_phases(tmp_path)
    phases["recover"][1]["summary"][field] = non_bool
    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert f"recover_{field}" in outcome["missing"]
    assert f"recover_{field}" not in outcome["failed"]


@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
def test_recovery_outcome_marks_false_lifecycle_gate_fail(
    tmp_path: Path, field: str
) -> None:
    phases = _build_recovery_phases(tmp_path)
    phases["stable"][1]["summary"][field] = False
    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "FAIL"
    assert f"stable_{field}" in outcome["failed"]
    assert f"stable_{field}" not in outcome["missing"]


@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
@pytest.mark.parametrize("non_bool", [1, 0, "true"])
def test_fault_outcome_marks_non_bool_lifecycle_gates_inconclusive(
    tmp_path: Path, field: str, non_bool: Any
) -> None:
    run_dir = tmp_path / "runs" / "fault" / "baseline"
    _write_valid_fault_results(run_dir, reps=2)
    run_path = run_dir / "run-result.json"
    run_obj = {"summary": complete_summary()}
    run_obj["summary"][field] = non_bool
    outcome = campaign_evidence.fault_outcome(
        run_path, run_obj, {"repetitions_per_case": 2}, _recovery_thresholds()
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert field in outcome["missing"]
    assert field not in outcome["failed"]


# ---------------------------------------------------------------------------
# Defect 2: stable/recover load gates distinguish INCONCLUSIVE/missing vs FAIL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase_label", ["stable", "recover"])
@pytest.mark.parametrize("verdict_value", [None, "INCONCLUSIVE", "", 123])
def test_recovery_load_gates_preserve_inconclusive_verdicts(
    tmp_path: Path, phase_label: str, verdict_value: Any
) -> None:
    phases = _build_recovery_phases(tmp_path)
    if verdict_value is None:
        phases[phase_label][1]["evaluation"] = {}
    else:
        phases[phase_label][1]["evaluation"] = {"verdict": verdict_value}
    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert f"{phase_label}_load_gates" in outcome["missing"]
    assert f"{phase_label}_load_gates" not in outcome["failed"]


@pytest.mark.parametrize("phase_label", ["stable", "recover"])
def test_recovery_load_gates_fail_only_on_explicit_fail(
    tmp_path: Path, phase_label: str
) -> None:
    phases = _build_recovery_phases(tmp_path)
    phases[phase_label][1]["evaluation"] = {"verdict": "FAIL"}
    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "FAIL"
    assert f"{phase_label}_load_gates" in outcome["failed"]
    assert f"{phase_label}_load_gates" not in outcome["missing"]


# ---------------------------------------------------------------------------
# Defect 3: corrupt/truncated/adversarial CSV, gzip, JSONL, and JSON artifacts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("metrics.csv", b"\xff\xfeinvalid-utf8\n"),
        ("metrics.csv", b"timestamp,rss_mb\n" + b"a" * (csv.field_size_limit() + 10) + b",100.0\n"),
        ("metrics.csv.gz", gzip.compress(b"timestamp,rss_mb\n1000,100.0\n")[:12]),
        ("metrics.csv.gz", b"not-a-valid-gzip-stream"),
    ],
)
def test_resource_series_isolates_corrupt_csv_and_gzip(
    tmp_path: Path, filename: str, content: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    phases = _build_recovery_phases(tmp_path)
    measurement = phases["recover"][0].parent / "measurement"
    (measurement / "metrics.csv").unlink()
    (measurement / filename).write_bytes(content)

    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "rss_mb" in outcome["missing"]
    assert filename in capsys.readouterr().err


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("k6.jsonl.gz", gzip.compress(b'{"metric":"benchmark_requests"}\n')[:12]),
        ("k6.jsonl.gz", b"not-gzip-data"),
        ("k6.jsonl", b'{"metric":"benchmark_requests","n":' + (b"9" * 5000) + b"}\n"),
        ("k6.jsonl", _deep_json_bytes() + b"\n"),
    ],
)
def test_load_samples_isolates_corrupt_jsonl_and_gzip(
    tmp_path: Path, filename: str, content: bytes
) -> None:
    phases = _build_recovery_phases(tmp_path)
    measurement = phases["recover"][0].parent / "measurement"
    (measurement / "k6.jsonl").unlink()
    (measurement / filename).write_bytes(content)

    outcome = campaign_evidence.recovery_outcome(
        phases, _recovery_settings(), _recovery_thresholds()
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "effective_qps" in outcome["missing"]


def test_json_lines_skips_oversized_int_and_deep_json_records(tmp_path: Path) -> None:
    jsonl = tmp_path / "k6.jsonl"
    valid_line = b'{"metric":"benchmark_requests","data":{"time":1000,"value":1}}\n'
    oversized_int = b'{"metric":"benchmark_requests","n":' + (b"1" * 5000) + b"}\n"
    deep_json = _deep_json_bytes() + b"\n"
    jsonl.write_bytes(oversized_int + deep_json + valid_line)

    records = list(validate_results.json_lines(jsonl))
    assert len(records) == 1
    assert records[0]["metric"] == "benchmark_requests"


@pytest.mark.parametrize(
    "content",
    [
        _deep_json_bytes(),
        b'{"n":' + (b"9" * 5000) + b"}",
        b"\xff\xfe",
    ],
)
def test_fault_outcome_and_aggregate_read_json_isolate_adversarial_json(
    tmp_path: Path, content: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = tmp_path / "runs" / "fault" / "baseline"
    fault_path = run_dir / "measurement" / "fault-results.json"
    fault_path.parent.mkdir(parents=True, exist_ok=True)
    fault_path.write_bytes(content)

    outcome = campaign_evidence.fault_outcome(
        run_dir / "run-result.json",
        {"summary": complete_summary()},
        {"repetitions_per_case": 2},
        _recovery_thresholds(),
    )
    assert outcome == {
        "verdict": "INCONCLUSIVE",
        "missing": ["fault-results.json"],
        "failed": [],
    }
    read_back = aggregate_report.read_json(fault_path)
    assert read_back == {"_artifact_error": str(fault_path)}
    assert str(fault_path) in capsys.readouterr().err


def test_aggregate_report_cli_survives_corrupt_recovery_gzip_artifacts(
    tmp_path: Path,
) -> None:
    configuration = campaign_data(tmp_path)
    config_path = tmp_path / "campaign.json"
    config_path.write_text(json.dumps(configuration), encoding="utf-8")
    (tmp_path / "manifest.json").write_text("{}", encoding="utf-8")

    phases = _build_recovery_phases(tmp_path)
    measurement = phases["recover"][0].parent / "measurement"
    (measurement / "metrics.csv").unlink()
    (measurement / "metrics.csv.gz").write_bytes(b"corrupt-gzip")
    (measurement / "k6.jsonl").unlink()
    (measurement / "k6.jsonl.gz").write_bytes(b"corrupt-gzip")

    result = subprocess.run(
        [
            sys.executable,
            aggregate_report.__file__,
            "--campaign",
            str(config_path),
            "--results",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    summary = json.loads((tmp_path / "final-summary.json").read_text(encoding="utf-8"))
    assert summary["verdict"] == "INCONCLUSIVE"


# ---------------------------------------------------------------------------
# Defect 4: campaign.run_once() survives corrupt summary / safety-stop JSON
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "corrupt_bytes",
    [b"{truncated", b"[]", b"\xff\xfe", _deep_json_bytes()],
)
def test_run_once_handles_corrupt_warmup_safety_stop_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_bytes: bytes
) -> None:
    cfg = campaign_data(tmp_path)
    cfg["versions"]["baseline"]["pid"] = 12345
    original_exists = Path.exists

    def fake_exists(path: Path) -> bool:
        if path.as_posix() == "/proc/12345":
            return True
        return original_exists(path)

    def fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        out_dir = Path(cmd[cmd.index("--output-dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "safety-stop.json").write_bytes(corrupt_bytes)
        return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match=r"during warmup \(unknown\)"):
        campaign.run_once(
            cfg, tmp_path / "results", "baseline", "matrix", "qps-100", 100, 10, 5, 1, 12345
        )


@pytest.mark.parametrize(
    "corrupt_bytes",
    [b"{truncated", b"[1, 2]", b"\xff\xfe", _deep_json_bytes()],
)
def test_run_once_checkpoints_and_preserves_safety_exit_on_corrupt_measurement_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_bytes: bytes
) -> None:
    cfg = campaign_data(tmp_path)
    cfg["versions"]["baseline"]["pid"] = 12345
    original_exists = Path.exists

    def fake_exists(path: Path) -> bool:
        if path.as_posix() == "/proc/12345":
            return True
        return original_exists(path)

    def fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        out_dir = Path(cmd[cmd.index("--output-dir") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run-summary.json").write_bytes(corrupt_bytes)
        (out_dir / "safety-stop.json").write_bytes(corrupt_bytes)
        return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)

    monkeypatch.setattr(Path, "exists", fake_exists)
    monkeypatch.setattr(campaign.subprocess, "run", fake_run)
    monkeypatch.setattr(campaign, "process_metadata", lambda _pid: {"pid": 12345})

    results_root = tmp_path / "results"
    with pytest.raises(RuntimeError, match=r"benchmark safety guard stopped.*\(unknown\)"):
        campaign.run_once(
            cfg, results_root, "baseline", "matrix", "qps-100", 100, 10, 0, 1, 12345
        )

    run_dir = results_root / "runs" / "matrix" / "baseline" / "qps-100" / "rep-1"
    checkpoint = json.loads((run_dir / "run-result.json").read_text(encoding="utf-8"))
    assert checkpoint["harness_exit_code"] == campaign.SAFETY_EXIT_CODE
    assert checkpoint["evaluation"]["verdict"] == "FAIL"
    assert "harness_exit_code" in checkpoint["evaluation"]["failed"]
    # Corrupt original run-summary.json is preserved untouched on disk.
    assert (run_dir / "measurement" / "run-summary.json").read_bytes() == corrupt_bytes


def test_completed_run_ignores_deep_json_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "run-result.json"
    path.write_bytes(_deep_json_bytes())
    identity = campaign.run_identity("baseline", "matrix", "qps-100", 100, 10, 0, 1)
    assert campaign.completed_run(path, identity) is None


# ---------------------------------------------------------------------------
# Defect 5: audit_campaign() rejects bool stand-ins for qps/duration/warmup
# ---------------------------------------------------------------------------


def _build_passing_audit_inputs(
    tmp_path: Path,
) -> tuple[
    dict[str, Any],
    list[tuple[Path, dict[str, Any]]],
    dict[str, dict[str, Any]],
    dict[tuple[str, int], dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, Any],
]:
    cfg = campaign_data(tmp_path)
    cfg["capacity"]["qps_resolution"] = 1
    cfg["capacity"]["confirm_repetitions"] = 1
    cfg["matrix"]["qps"] = [1, 2, 3, 4, 5]
    cfg["matrix"]["repetitions"] = 1
    cfg["matrix"]["duration_seconds"] = 1
    cfg["matrix"]["warmup_seconds"] = 1
    cfg["soak"]["duration_seconds"] = 1
    cfg["soak"]["warmup_seconds"] = 0
    cfg["recovery"]["repetitions"] = 1
    cfg["recovery"]["stable_seconds"] = 1
    cfg["recovery"]["overload_seconds"] = 1
    cfg["recovery"]["recover_seconds"] = 1
    cfg["fault"]["duration_seconds"] = 1
    cfg["fault"]["warmup_seconds"] = 0

    capacities = {
        version: {
            "maximum_sustainable_qps": 1,
            "first_failed_qps": 2,
            "boundary_confirmed": True,
            "safety_limit_reached": False,
            "confirmation": {"1": ["PASS"], "2": ["FAIL"]},
        }
        for version in ("baseline", "optimized")
    }
    items: list[tuple[Path, dict[str, Any]]] = []
    recovery: dict[tuple[str, int], dict[str, Any]] = {}
    faults: dict[str, dict[str, Any]] = {}

    for version in ("baseline", "optimized"):
        for qps in (1, 2, 3, 4, 5):
            items.append(
                (
                    tmp_path / f"matrix-{version}-{qps}.json",
                    {
                        "scenario": "matrix",
                        "version": version,
                        "label": f"qps-{qps}",
                        "repetition": 1,
                        "qps": qps,
                        "duration_seconds": 1,
                        "warmup_seconds": 1,
                        "evaluation": {"verdict": "PASS"},
                    },
                )
            )
        items.append(
            (
                tmp_path / f"soak-{version}.json",
                {
                    "scenario": "soak",
                    "version": version,
                    "label": "qps-1",
                    "repetition": 1,
                    "qps": 1,
                    "duration_seconds": 1,
                    "warmup_seconds": 0,
                    "evaluation": {"verdict": "PASS"},
                },
            )
        )
        for label, qps in (("stable", 1), ("overload", 2), ("recover", 1)):
            items.append(
                (
                    tmp_path / f"recovery-{version}-{label}.json",
                    {
                        "scenario": "recovery",
                        "version": version,
                        "label": label,
                        "repetition": 1,
                        "qps": qps,
                        "duration_seconds": 1,
                        "warmup_seconds": 0,
                        "evaluation": {"verdict": "PASS"},
                    },
                )
            )
        recovery[(version, 1)] = {"verdict": "PASS"}
        items.append(
            (
                tmp_path / f"fault-{version}.json",
                {
                    "scenario": "fault",
                    "version": version,
                    "label": "fault",
                    "repetition": 1,
                    "qps": 1,
                    "duration_seconds": 1,
                    "warmup_seconds": 0,
                    "evaluation": {"verdict": "PASS"},
                },
            )
        )
        faults[version] = {"verdict": "PASS"}

    regression = {
        "full": True,
        "checks": [
            {"command": "diff-cover coverage.xml", "exit_code": 0},
            {"command": "cargo fmt --check", "exit_code": 0},
            {"command": "cargo clippy --all-targets", "exit_code": 0},
            {"command": "cargo test", "exit_code": 0},
        ],
    }
    return cfg, items, capacities, recovery, faults, regression


@pytest.mark.parametrize(
    ("scenario", "label", "field", "bad_bool", "expected_issue"),
    [
        ("matrix", "qps-1", "qps", True, "baseline matrix 1 QPS rep 1 did not pass"),
        ("matrix", "qps-1", "duration_seconds", True, "baseline matrix 1 QPS rep 1 did not pass"),
        ("matrix", "qps-1", "warmup_seconds", True, "baseline matrix 1 QPS rep 1 did not pass"),
        ("soak", "qps-1", "qps", True, "baseline soak run did not pass the frozen window"),
        ("soak", "qps-1", "warmup_seconds", False, "baseline soak run did not pass the frozen window"),
        ("recovery", "stable", "qps", True, "baseline recovery stable rep 1 has drifted inputs"),
        ("recovery", "stable", "duration_seconds", True, "baseline recovery stable rep 1 has drifted inputs"),
        ("recovery", "stable", "warmup_seconds", False, "baseline recovery stable rep 1 has drifted inputs"),
        ("fault", "fault", "qps", True, "baseline fault run is missing or has drifted inputs"),
        ("fault", "fault", "duration_seconds", True, "baseline fault run is missing or has drifted inputs"),
        ("fault", "fault", "warmup_seconds", False, "baseline fault run is missing or has drifted inputs"),
    ],
)
def test_audit_campaign_rejects_bool_stand_ins(
    tmp_path: Path,
    scenario: str,
    label: str,
    field: str,
    bad_bool: bool,
    expected_issue: str,
) -> None:
    cfg, items, capacities, recovery, faults, regression = _build_passing_audit_inputs(tmp_path)
    # Sanity check: pristine fixture passes cleanly.
    assert (
        campaign_evidence.audit_campaign(
            cfg, items, capacities, recovery, faults, regression
        )
        == []
    )
    mutated = deepcopy(items)
    for _, run in mutated:
        if (
            run["version"] == "baseline"
            and run["scenario"] == scenario
            and run["label"] == label
        ):
            run[field] = bad_bool
            break
    issues = campaign_evidence.audit_campaign(
        cfg, mutated, capacities, recovery, faults, regression
    )
    assert expected_issue in issues
