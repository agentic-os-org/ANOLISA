"""Integrity regressions for campaign evidence, recovery/fault gates, and run artifacts."""

from __future__ import annotations

import csv
import gzip
import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

BENCHMARK_DIR = Path(__file__).parents[1]
for _subdir in ("campaign", "single_run"):
    _path = str(BENCHMARK_DIR / _subdir)
    if _path not in sys.path:
        sys.path.insert(0, _path)

aggregate_report = importlib.import_module("aggregate_report")
campaign = importlib.import_module("campaign")
campaign_evaluation = importlib.import_module("campaign_evaluation")
campaign_evidence = importlib.import_module("campaign_evidence")
run_campaign = importlib.import_module("run_campaign")
validate_results = importlib.import_module("validate_results")

_OMIT = object()


def _summary(qps: float = 2.0) -> dict[str, Any]:
    return {
        "input_qps": qps,
        "effective_qps": qps,
        "http_success_rate": 1.0,
        "http_error_rate": 0.0,
        "timeout_rate": 0.0,
        "trace_completeness": 1.0,
        "token_accuracy": 1.0,
        "drop_rate": 0.0,
        "latency_ms": {"p99": 10.0},
        "resources": {
            "rss_mb": {"avg": 100.0, "max": 110.0},
            "channel_length": {"avg": 2.0, "max": 3.0},
            "connection_cache_bytes": {"avg": 20.0, "max": 30.0},
        },
        "process_survived": True,
        "runtime_clean": True,
    }


def _thresholds() -> dict[str, float]:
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


def _valid_metrics_csv(*, optional_columns: bool = True) -> bytes:
    if optional_columns:
        text = (
            "timestamp,rss_mb,channel_length,connection_cache_bytes\n"
            "0,130,5,50\n"
            "1,105,2,20\n"
            "2,104,2,20\n"
            "3,103,2,20\n"
        )
    else:
        text = "timestamp,rss_mb\n0,130\n1,105\n2,104\n3,103\n"
    return text.encode("utf-8")


def _valid_k6_jsonl() -> bytes:
    rows = []
    for second in range(4):
        request_count = 1 if second == 0 else 2
        for _ in range(request_count):
            rows.append(
                {
                    "metric": "benchmark_requests",
                    "data": {"time": str(second), "value": 1},
                }
            )
        rows.append(
            {
                "metric": "benchmark_latency",
                "data": {"time": str(second), "value": 20 if second == 0 else 10},
            }
        )
    return ("\n".join(json.dumps(row) for row in rows) + "\n").encode("utf-8")


def _write_recovery_artifacts(
    run_path: Path,
    *,
    compressed_metrics: bool = False,
    compressed_k6: bool = True,
    optional_columns: bool = True,
) -> Path:
    measurement = run_path.parent / "measurement"
    measurement.mkdir(parents=True, exist_ok=True)
    csv_bytes = _valid_metrics_csv(optional_columns=optional_columns)
    if compressed_metrics:
        (measurement / "metrics.csv.gz").write_bytes(gzip.compress(csv_bytes))
    else:
        (measurement / "metrics.csv").write_bytes(csv_bytes)
    k6_bytes = _valid_k6_jsonl()
    if compressed_k6:
        (measurement / "k6.jsonl.gz").write_bytes(gzip.compress(k6_bytes))
    else:
        (measurement / "k6.jsonl").write_bytes(k6_bytes)
    return measurement


def _recovery_phases(
    tmp_path: Path,
    *,
    compressed_metrics: bool = False,
    compressed_k6: bool = True,
    optional_columns: bool = True,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    phases: dict[str, tuple[Path, dict[str, Any]]] = {}
    for label in campaign_evidence.RECOVERY_PHASES:
        run_path = tmp_path / label / "run-result.json"
        run = {
            "scenario": "recovery",
            "version": "baseline",
            "repetition": 1,
            "label": label,
            "summary": _summary(),
            "evaluation": {"verdict": "FAIL" if label == "overload" else "PASS"},
            "started_at_unix": 0,
        }
        phases[label] = (run_path, run)
        if label == "recover":
            _write_recovery_artifacts(
                run_path,
                compressed_metrics=compressed_metrics,
                compressed_k6=compressed_k6,
                optional_columns=optional_columns,
            )
    return phases


def _write_fault_results(run_path: Path, payload: bytes | None = None) -> Path:
    measurement = run_path.parent / "measurement"
    measurement.mkdir(parents=True, exist_ok=True)
    path = measurement / "fault-results.json"
    if payload is None:
        data = {
            "outcomes": {name: {"handled": 1} for name in campaign_evidence.FAULT_CASES},
            "server_healthy_after": True,
            "sse_truncation_verified": True,
            "process_alive_before": True,
            "process_alive_after": True,
        }
        path.write_text(json.dumps(data), encoding="utf-8")
    else:
        path.write_bytes(payload)
    return path


def _campaign_config(tmp_path: Path) -> dict[str, Any]:
    binary = tmp_path / "agentsight"
    config = tmp_path / "agentsight.json"
    log_file = tmp_path / "agentsight.log"
    binary.write_bytes(b"binary")
    config.write_text("{}", encoding="utf-8")
    log_file.write_text("", encoding="utf-8")
    return {
        "schema_version": 1,
        "versions": {
            "baseline": {
                "commit": "base",
                "binary": str(binary),
                "config": str(config),
                "db": str(tmp_path / "base.db"),
                "log_file": str(log_file),
            },
            "optimized": {
                "commit": "opt",
                "binary": str(binary),
                "config": str(config),
                "db": str(tmp_path / "opt.db"),
                "log_file": str(log_file),
            },
        },
        "load": {"protocol": "sse", "payload_kb": 1, "chunks": 2, "chunk_bytes": 16},
        "thresholds": _thresholds(),
        "safety": {
            "max_results_gb": 30,
            "min_free_disk_gb": 5,
            "min_available_memory_mb": 2048,
            "max_agentsight_rss_mb": 1536,
            "max_k6_vus": 256,
        },
    }


def _ensure_proc(monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    proc_path = Path(f"/proc/{pid}")
    if proc_path.exists():
        return
    original_exists = Path.exists

    def fake_exists(self: Path) -> bool:
        if self == proc_path:
            return True
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)


def _formal_evidence(
    *,
    resolution: int = 1,
    max_qps: int = 1,
    fail_qps: int = 2,
    matrix_qps: list[int] | None = None,
    duration: int = 1,
    warmup: int = 0,
) -> tuple[Any, ...]:
    selected_matrix = matrix_qps or [1, 2, 3, 4, 5]
    soak_qps = max(resolution, int(max_qps * 0.8 / resolution) * resolution)
    campaign_data = {
        "capacity": {"qps_resolution": resolution, "confirm_repetitions": 1},
        "matrix": {
            "qps": selected_matrix,
            "repetitions": 1,
            "warmup_seconds": warmup,
            "duration_seconds": duration,
        },
        "soak": {"warmup_seconds": warmup, "duration_seconds": duration},
        "recovery": {
            "repetitions": 1,
            "stable_seconds": duration,
            "overload_seconds": duration,
            "recover_seconds": duration,
        },
        "fault": {"duration_seconds": duration, "warmup_seconds": warmup},
    }
    capacities = {
        version: {
            "maximum_sustainable_qps": max_qps,
            "first_failed_qps": fail_qps,
            "safety_limit_reached": False,
            "boundary_confirmed": True,
            "confirmation": {
                str(max_qps): ["PASS"],
                str(fail_qps): ["FAIL"],
            },
        }
        for version in campaign_evidence.VERSIONS
    }
    items: list[tuple[Path, dict[str, Any]]] = []
    for version in campaign_evidence.VERSIONS:
        for qps in selected_matrix:
            items.append(
                (
                    Path(f"/{version}/matrix/{qps}/1/run-result.json"),
                    {
                        "scenario": "matrix",
                        "version": version,
                        "label": f"qps-{qps}",
                        "qps": qps,
                        "repetition": 1,
                        "duration_seconds": duration,
                        "warmup_seconds": warmup,
                        "evaluation": {"verdict": "PASS"},
                    },
                )
            )
        items.append(
            (
                Path(f"/{version}/soak/run-result.json"),
                {
                    "scenario": "soak",
                    "version": version,
                    "qps": soak_qps,
                    "label": f"qps-{soak_qps}",
                    "duration_seconds": duration,
                    "warmup_seconds": warmup,
                    "evaluation": {"verdict": "PASS"},
                    "summary": _summary(),
                },
            )
        )
        for label, phase_qps in (
            ("stable", soak_qps),
            ("overload", fail_qps),
            ("recover", soak_qps),
        ):
            items.append(
                (
                    Path(f"/{version}/recovery/{label}/1/run-result.json"),
                    {
                        "scenario": "recovery",
                        "version": version,
                        "label": label,
                        "repetition": 1,
                        "qps": phase_qps,
                        "duration_seconds": duration,
                        "warmup_seconds": 0,
                    },
                )
            )
        items.append(
            (
                Path(f"/{version}/fault/run-result.json"),
                {
                    "scenario": "fault",
                    "version": version,
                    "qps": soak_qps,
                    "duration_seconds": duration,
                    "warmup_seconds": warmup,
                },
            )
        )
    recovery = {(version, 1): {"verdict": "PASS"} for version in campaign_evidence.VERSIONS}
    faults = {version: {"verdict": "PASS"} for version in campaign_evidence.VERSIONS}
    regression = {
        "full": True,
        "checks": [
            {"command": command, "exit_code": 0}
            for command in (
                "python -m diff_cover.diff_cover_tool coverage.xml --fail-under=85",
                "cargo fmt --all -- --check",
                "cargo clippy --workspace --all-targets -- -D warnings",
                "cargo test --workspace",
            )
        ],
    }
    return campaign_data, items, capacities, recovery, faults, regression


@pytest.mark.parametrize("label", campaign_evidence.RECOVERY_PHASES)
@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
@pytest.mark.parametrize("stand_in", [1, 0, 1.0, "true"])
def test_recovery_lifecycle_gates_reject_integer_stand_ins(
    tmp_path: Path, label: str, field: str, stand_in: object
) -> None:
    phases = _recovery_phases(tmp_path)
    phases[label][1]["summary"][field] = stand_in

    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "INCONCLUSIVE"
    assert outcome["missing"] == [f"{label}_{field}"]
    assert outcome["failed"] == []


@pytest.mark.parametrize("label", campaign_evidence.RECOVERY_PHASES)
@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
def test_recovery_lifecycle_gates_still_fail_on_explicit_false(
    tmp_path: Path, label: str, field: str
) -> None:
    phases = _recovery_phases(tmp_path)
    phases[label][1]["summary"][field] = False

    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "FAIL"
    assert outcome["missing"] == []
    assert outcome["failed"] == [f"{label}_{field}"]


@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
@pytest.mark.parametrize("stand_in", [1, 0, 1.0, "true"])
def test_fault_lifecycle_gates_reject_integer_stand_ins(
    tmp_path: Path, field: str, stand_in: object
) -> None:
    run_path = tmp_path / "fault" / "run-result.json"
    _write_fault_results(run_path)
    measured = _summary()
    measured[field] = stand_in

    outcome = campaign_evidence.fault_outcome(
        run_path, {"summary": measured}, {"repetitions_per_case": 1}, _thresholds()
    )

    assert outcome["verdict"] == "INCONCLUSIVE"
    assert outcome["missing"] == [field]
    assert outcome["failed"] == []


@pytest.mark.parametrize("field", ["process_survived", "runtime_clean"])
def test_fault_lifecycle_gates_still_fail_on_explicit_false(
    tmp_path: Path, field: str
) -> None:
    run_path = tmp_path / "fault" / "run-result.json"
    _write_fault_results(run_path)
    measured = _summary()
    measured[field] = False

    outcome = campaign_evidence.fault_outcome(
        run_path, {"summary": measured}, {"repetitions_per_case": 1}, _thresholds()
    )

    assert outcome["verdict"] == "FAIL"
    assert outcome["missing"] == []
    assert outcome["failed"] == [field]


@pytest.mark.parametrize(
    ("raw_verdict", "expected"),
    [
        ("PASS", True),
        ("FAIL", False),
        ("INCONCLUSIVE", None),
        (None, None),
        ("", None),
        ("RUNNING", None),
        (True, None),
        (1, None),
        (["PASS"], None),
    ],
)
def test_verdict_gate_classifies_terminal_and_missing_verdicts(
    raw_verdict: object, expected: bool | None
) -> None:
    assert campaign_evaluation.verdict_gate(raw_verdict) is expected


@pytest.mark.parametrize("label", ["stable", "recover"])
@pytest.mark.parametrize(
    ("evaluation_value", "expected_verdict"),
    [
        (_OMIT, "INCONCLUSIVE"),
        (None, "INCONCLUSIVE"),
        ({}, "INCONCLUSIVE"),
        (["PASS"], "INCONCLUSIVE"),
        ({"verdict": None}, "INCONCLUSIVE"),
        ({"verdict": "INCONCLUSIVE"}, "INCONCLUSIVE"),
        ({"verdict": "RUNNING"}, "INCONCLUSIVE"),
        ({"verdict": "FAIL"}, "FAIL"),
        ({"verdict": "PASS"}, "PASS"),
    ],
)
def test_recovery_load_gates_distinguish_inconclusive_from_fail(
    tmp_path: Path,
    label: str,
    evaluation_value: object,
    expected_verdict: str,
) -> None:
    phases = _recovery_phases(tmp_path)
    if evaluation_value is _OMIT:
        del phases[label][1]["evaluation"]
    else:
        phases[label][1]["evaluation"] = evaluation_value

    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    gate = f"{label}_load_gates"
    assert outcome["verdict"] == expected_verdict
    assert outcome["missing"] == ([gate] if expected_verdict == "INCONCLUSIVE" else [])
    assert outcome["failed"] == ([gate] if expected_verdict == "FAIL" else [])


def test_recovery_keeps_missing_optional_metrics_columns_omitted(tmp_path: Path) -> None:
    phases = _recovery_phases(tmp_path, optional_columns=False)

    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "PASS"
    assert outcome["missing"] == []
    assert outcome["failed"] == []
    assert outcome["seconds"] == {
        "effective_qps": 1.0,
        "latency_p99_ms": 1.0,
        "rss_mb": 1.0,
    }


@pytest.mark.parametrize(
    ("damage", "filename"),
    [
        ("truncated_gz", "metrics.csv.gz"),
        ("bad_gzip", "metrics.csv.gz"),
        ("corrupt_crc", "metrics.csv.gz"),
        ("corrupt_deflate", "metrics.csv.gz"),
        ("oversized_csv_field", "metrics.csv"),
        ("bad_utf8_csv", "metrics.csv"),
    ],
)
def test_corrupt_metrics_artifact_degrades_to_inconclusive(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: str,
    filename: str,
) -> None:
    phases = _recovery_phases(
        tmp_path, compressed_metrics=filename.endswith(".gz"), compressed_k6=True
    )
    recover_path = phases["recover"][0]
    measurement = recover_path.parent / "measurement"
    target = measurement / filename
    valid_gz = gzip.compress(_valid_metrics_csv())
    if damage == "truncated_gz":
        # Stripping the 4-byte ISIZE trailer yields all rows before EOFError.
        target.write_bytes(valid_gz[:-4])
    elif damage == "bad_gzip":
        target.write_bytes(b"not a gzip archive")
    elif damage == "corrupt_crc":
        target.write_bytes(valid_gz[:-8] + bytes(b ^ 0xFF for b in valid_gz[-8:]))
    elif damage == "corrupt_deflate":
        # Byte 10 starts the deflate stream (FLG=0); 0xFF sets reserved BTYPE=11 -> zlib.error.
        target.write_bytes(valid_gz[:10] + b"\xff\xff\xff\xff" + valid_gz[14:])
    elif damage == "oversized_csv_field":
        oversized = b"9" * (csv.field_size_limit() + 1)
        target.write_bytes(b"timestamp,rss_mb\n0," + oversized + b"\n")
    else:
        target.write_bytes(b"timestamp,rss_mb\n0,100\n\xff\xfe\n")

    assert campaign_evidence.resource_samples(recover_path, "rss_mb") == []
    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "INCONCLUSIVE"
    assert outcome["seconds"]["rss_mb"] is None
    assert "rss_mb" in outcome["missing"]
    assert filename in outcome["missing"]
    assert str(target) in capsys.readouterr().err

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    written = aggregate_report.write_recovery(
        report_dir,
        list(phases.values()),
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )
    assert written[("baseline", 1)]["verdict"] == "INCONCLUSIVE"
    assert filename in (report_dir / "recovery-report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "filename"),
    [
        ("truncated_gz", "k6.jsonl.gz"),
        ("bad_gzip", "k6.jsonl.gz"),
        ("corrupt_crc", "k6.jsonl.gz"),
        ("corrupt_deflate", "k6.jsonl.gz"),
        ("oversized_int_json", "k6.jsonl"),
    ],
)
def test_corrupt_k6_artifact_degrades_to_inconclusive(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    damage: str,
    filename: str,
) -> None:
    phases = _recovery_phases(
        tmp_path, compressed_metrics=False, compressed_k6=filename.endswith(".gz")
    )
    recover_path = phases["recover"][0]
    measurement = recover_path.parent / "measurement"
    target = measurement / filename
    valid_gz = gzip.compress(_valid_k6_jsonl())
    if damage == "truncated_gz":
        target.write_bytes(valid_gz[:-4])
    elif damage == "bad_gzip":
        target.write_bytes(b"not a gzip archive")
    elif damage == "corrupt_crc":
        target.write_bytes(valid_gz[:-8] + bytes(b ^ 0xFF for b in valid_gz[-8:]))
    elif damage == "corrupt_deflate":
        target.write_bytes(valid_gz[:10] + b"\xff\xff\xff\xff" + valid_gz[14:])
    else:
        # 5001-digit integer exceeds Python's 4300-digit int-str limit (plain ValueError,
        # not JSONDecodeError), proving partial valid records before it are discarded.
        target.write_bytes(
            _valid_k6_jsonl()
            + b'{"metric": "benchmark_requests", "data": {"time": 4, "value": 1'
            + b"0" * 5000
            + b"}}\n"
        )

    assert campaign_evidence.load_samples(recover_path) == {
        "effective_qps": [],
        "latency_p99_ms": [],
    }
    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "INCONCLUSIVE"
    assert outcome["seconds"]["effective_qps"] is None
    assert outcome["seconds"]["latency_p99_ms"] is None
    assert "effective_qps" in outcome["missing"]
    assert "latency_p99_ms" in outcome["missing"]
    assert filename in outcome["missing"]
    assert str(target) in capsys.readouterr().err

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    written = aggregate_report.write_recovery(
        report_dir,
        list(phases.values()),
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )
    assert written[("baseline", 1)]["verdict"] == "INCONCLUSIVE"
    assert filename in (report_dir / "recovery-report.md").read_text(encoding="utf-8")


def test_k6_recursion_error_degrades_to_inconclusive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    phases = _recovery_phases(tmp_path, compressed_metrics=False, compressed_k6=False)
    recover_path = phases["recover"][0]
    target = recover_path.parent / "measurement" / "k6.jsonl"

    def raise_recursion(_text: str, *_args: object, **_kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(validate_results.json, "loads", raise_recursion)

    assert campaign_evidence.load_samples(recover_path) == {
        "effective_qps": [],
        "latency_p99_ms": [],
    }
    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "INCONCLUSIVE"
    assert outcome["seconds"]["effective_qps"] is None
    assert outcome["seconds"]["latency_p99_ms"] is None
    assert "effective_qps" in outcome["missing"]
    assert "latency_p99_ms" in outcome["missing"]
    assert "k6.jsonl" in outcome["missing"]
    assert str(target) in capsys.readouterr().err

    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    written = aggregate_report.write_recovery(
        report_dir,
        list(phases.values()),
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )
    assert written[("baseline", 1)]["verdict"] == "INCONCLUSIVE"
    assert "k6.jsonl" in (report_dir / "recovery-report.md").read_text(encoding="utf-8")


def test_valid_gzip_recovery_artifacts_pass(tmp_path: Path) -> None:
    phases = _recovery_phases(tmp_path, compressed_metrics=True, compressed_k6=True)

    outcome = campaign_evidence.recovery_outcome(
        phases,
        {"tolerance_ratio": 0.1, "recovery_window_seconds": 2},
        _thresholds(),
    )

    assert outcome["verdict"] == "PASS"
    assert outcome["missing"] == []
    assert outcome["failed"] == []
    assert set(outcome["seconds"].values()) == {1.0}


def test_fault_outcome_isolates_oversized_int_and_recursion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_path = tmp_path / "fault" / "run-result.json"
    _write_fault_results(
        run_path,
        b'{"outcomes": {"invalid_json": {"handled": 1' + b"0" * 5000 + b"}}}\n",
    )

    outcome = campaign_evidence.fault_outcome(
        run_path, {"summary": _summary()}, {"repetitions_per_case": 1}, _thresholds()
    )
    assert outcome == {
        "verdict": "INCONCLUSIVE",
        "missing": ["fault-results.json"],
        "failed": [],
    }

    _write_fault_results(run_path)

    def raise_recursion(_text: str, *_args: object, **_kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(campaign_evidence.json, "loads", raise_recursion)
    recursion_outcome = campaign_evidence.fault_outcome(
        run_path, {"summary": _summary()}, {"repetitions_per_case": 1}, _thresholds()
    )
    assert recursion_outcome == {
        "verdict": "INCONCLUSIVE",
        "missing": ["fault-results.json"],
        "failed": [],
    }


@pytest.mark.parametrize(
    "corrupt_payload",
    [b'{"input_qps": 100,', b"\xff\xfe", b"[]", b"null"],
)
def test_run_once_guards_corrupt_run_summary_and_preserves_raw_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_payload: bytes,
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)
    results = tmp_path / "results"
    calls = 0

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        if calls == 1:
            (output / "run-summary.json").write_bytes(corrupt_payload)
        else:
            (output / "run-summary.json").write_text(
                json.dumps(_summary(100.0)), encoding="utf-8"
            )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    first = campaign.run_once(
        data, results, "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid
    )
    run_dir = results / "runs" / "matrix" / "baseline" / "qps-100" / "rep-1"
    raw_summary = run_dir / "measurement" / "run-summary.json"
    written_result = json.loads((run_dir / "run-result.json").read_text(encoding="utf-8"))

    assert first["evaluation"]["verdict"] == "INCONCLUSIVE"
    assert "run-summary.json" in first["evaluation"]["missing"]
    assert "run-summary.json" in first["artifact_errors"]
    assert written_result["artifact_errors"] == first["artifact_errors"]
    assert raw_summary.read_bytes() == corrupt_payload

    resumed = campaign.run_once(
        data, results, "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid, resume=True
    )
    assert calls == 2
    assert resumed["evaluation"]["verdict"] == "PASS"
    assert "artifact_errors" not in resumed
    assert list(results.glob("incomplete/**/run-summary.json"))


@pytest.mark.parametrize("corrupt_payload", [b'{"reason":', b"\xff\xfe", b"[]"])
@pytest.mark.parametrize("corrupt_summary", [False, True])
def test_run_once_guards_corrupt_safety_stop_and_records_safety_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_payload: bytes,
    corrupt_summary: bool,
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)
    results = tmp_path / "results"
    bad_summary = b'{"broken":'

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        if corrupt_summary:
            (output / "run-summary.json").write_bytes(bad_summary)
        else:
            (output / "run-summary.json").write_text(
                json.dumps(_summary(100.0)), encoding="utf-8"
            )
        (output / "safety-stop.json").write_bytes(corrupt_payload)
        return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="unreadable safety-stop\\.json"):
        campaign.run_once(
            data, results, "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid
        )

    run_dir = results / "runs" / "matrix" / "baseline" / "qps-100" / "rep-1"
    recorded = json.loads((run_dir / "run-result.json").read_text(encoding="utf-8"))
    assert recorded["harness_exit_code"] == campaign.SAFETY_EXIT_CODE
    assert recorded["evaluation"]["verdict"] == "FAIL"
    assert "harness_exit_code" in recorded["evaluation"]["failed"]
    assert "safety-stop.json" in recorded["evaluation"]["missing"]
    assert "safety-stop.json" in recorded["artifact_errors"]
    assert (run_dir / "measurement" / "safety-stop.json").read_bytes() == corrupt_payload
    if corrupt_summary:
        assert "run-summary.json" in recorded["artifact_errors"]
        assert (run_dir / "measurement" / "run-summary.json").read_bytes() == bad_summary


def test_run_once_preserves_valid_safety_stop_when_summary_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)
    results = tmp_path / "results"

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "run-summary.json").write_bytes(b'{"truncated":')
        (output / "safety-stop.json").write_text(
            json.dumps({"reason": "available_memory"}), encoding="utf-8"
        )
        return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="available_memory"):
        campaign.run_once(
            data, results, "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid
        )

    run_dir = results / "runs" / "matrix" / "baseline" / "qps-100" / "rep-1"
    recorded = json.loads((run_dir / "run-result.json").read_text(encoding="utf-8"))
    assert recorded["harness_exit_code"] == campaign.SAFETY_EXIT_CODE
    assert recorded["summary"]["safety_stop"]["reason"] == "available_memory"
    assert "run-summary.json" in recorded["artifact_errors"]


def test_run_once_rejects_corrupt_safety_stop_on_zero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)
    results = tmp_path / "results"

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "run-summary.json").write_text(
            json.dumps(_summary(100.0)), encoding="utf-8"
        )
        (output / "safety-stop.json").write_bytes(b'{"reason":')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="unreadable safety-stop\\.json"):
        campaign.run_once(
            data, results, "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid
        )
    run_dir = results / "runs" / "matrix" / "baseline" / "qps-100" / "rep-1"
    recorded = json.loads((run_dir / "run-result.json").read_text(encoding="utf-8"))
    assert recorded["evaluation"]["verdict"] == "INCONCLUSIVE"
    assert recorded["evaluation"]["missing"] == ["safety-stop.json"]
    assert "safety-stop.json" in recorded["artifact_errors"]


def test_run_once_guards_corrupt_warmup_safety_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "safety-stop.json").write_bytes(b"[]")
        return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    with pytest.raises(
        RuntimeError, match="during warmup.*unreadable safety-stop\\.json"
    ):
        campaign.run_once(
            data, tmp_path / "results", "baseline", "matrix", "qps-100", 100, 1, 1, 1, pid
        )


def test_run_once_valid_summary_records_pass_without_artifact_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "run-summary.json").write_text(
            json.dumps(_summary(100.0)), encoding="utf-8"
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    result = campaign.run_once(
        data, tmp_path / "results", "baseline", "matrix", "qps-100", 100, 1, 0, 1, pid
    )
    assert result["evaluation"]["verdict"] == "PASS"
    assert "artifact_errors" not in result


@pytest.mark.parametrize(
    ("scenario", "field", "bad_value", "expected_fragment"),
    [
        ("matrix", "qps", True, "baseline matrix 1 QPS rep 1 did not pass"),
        ("matrix", "duration_seconds", True, "baseline matrix 1 QPS rep 1 did not pass"),
        ("matrix", "warmup_seconds", False, "baseline matrix 1 QPS rep 1 did not pass"),
        ("soak", "qps", True, "baseline soak run did not pass the frozen window"),
        (
            "soak",
            "duration_seconds",
            True,
            "baseline soak run did not pass the frozen window",
        ),
        (
            "soak",
            "warmup_seconds",
            False,
            "baseline soak run did not pass the frozen window",
        ),
        (
            "recovery",
            "qps",
            True,
            "baseline recovery stable rep 1 has drifted inputs",
        ),
        (
            "recovery",
            "duration_seconds",
            True,
            "baseline recovery stable rep 1 has drifted inputs",
        ),
        (
            "recovery",
            "warmup_seconds",
            False,
            "baseline recovery stable rep 1 has drifted inputs",
        ),
        (
            "fault",
            "qps",
            True,
            "baseline fault run is missing or has drifted inputs",
        ),
        (
            "fault",
            "duration_seconds",
            True,
            "baseline fault run is missing or has drifted inputs",
        ),
        (
            "fault",
            "warmup_seconds",
            False,
            "baseline fault run is missing or has drifted inputs",
        ),
    ],
)
def test_audit_campaign_rejects_boolean_run_gate_inputs(
    scenario: str,
    field: str,
    bad_value: bool,
    expected_fragment: str,
) -> None:
    campaign_data, items, capacities, recovery, faults, regression = _formal_evidence(
        resolution=1, max_qps=1, fail_qps=2, duration=1, warmup=0
    )
    assert (
        campaign_evidence.audit_campaign(
            campaign_data, items, capacities, recovery, faults, regression
        )
        == []
    )

    for _, run in items:
        if run["version"] != "baseline" or run["scenario"] != scenario:
            continue
        if scenario == "matrix" and run["qps"] != 1:
            continue
        if scenario == "recovery" and run["label"] != "stable":
            continue
        run[field] = bad_value
        break

    issues = campaign_evidence.audit_campaign(
        campaign_data, items, capacities, recovery, faults, regression
    )
    assert expected_fragment in issues


@pytest.mark.parametrize(
    ("scenario", "expected_fragment"),
    [
        ("matrix", "baseline matrix 1 QPS rep 1 did not pass"),
        ("soak", "baseline soak run did not pass the frozen window"),
        ("fault", "baseline fault run is missing or has drifted inputs"),
    ],
)
def test_audit_campaign_rejects_boolean_true_warmup_for_one_second(
    scenario: str, expected_fragment: str
) -> None:
    campaign_data, items, capacities, recovery, faults, regression = _formal_evidence(
        resolution=1, max_qps=1, fail_qps=2, duration=1, warmup=1
    )
    assert (
        campaign_evidence.audit_campaign(
            campaign_data, items, capacities, recovery, faults, regression
        )
        == []
    )

    for _, run in items:
        if run["version"] != "baseline" or run["scenario"] != scenario:
            continue
        if scenario == "matrix" and run["qps"] != 1:
            continue
        run["warmup_seconds"] = True
        break

    issues = campaign_evidence.audit_campaign(
        campaign_data, items, capacities, recovery, faults, regression
    )
    assert expected_fragment in issues


def test_matches_int_rejects_booleans_floats_and_none() -> None:
    assert campaign_evidence.matches_int(0, 0) is True
    assert campaign_evidence.matches_int(100, 100) is True
    assert campaign_evidence.matches_int(False, 0) is False
    assert campaign_evidence.matches_int(True, 1) is False
    assert campaign_evidence.matches_int(0, False) is False
    assert campaign_evidence.matches_int(1, True) is False
    assert campaign_evidence.matches_int(0.0, 0) is False
    assert campaign_evidence.matches_int(1.0, 1) is False
    assert campaign_evidence.matches_int(None, None) is False


def test_fault_outcome_rejects_run_level_artifact_errors(tmp_path: Path) -> None:
    run_dir = tmp_path / "fault-run"
    meas = run_dir / "measurement"
    meas.mkdir(parents=True)
    (meas / "fault-results.json").write_text(
        json.dumps(
            {
                "outcomes": {
                    name: {"handled": 2} for name in campaign_evidence.FAULT_CASES
                },
                "server_healthy_after": True,
                "process_alive_before": True,
                "process_alive_after": True,
                "sse_truncation_verified": True,
            }
        ),
        encoding="utf-8",
    )
    run_path = run_dir / "run-result.json"
    run = {
        "version": "optimized",
        "scenario": "fault",
        "summary": {
            "http_success_rate": 1.0,
            "trace_completeness": 1.0,
            "token_accuracy": 1.0,
            "process_survived": True,
            "runtime_clean": True,
        },
        "artifact_errors": {"safety-stop.json": "corrupt"},
    }
    outcome = campaign_evidence.fault_outcome(
        run_path,
        run,
        {"repetitions_per_case": 2},
        {"min_http_success_rate": 0.99, "min_trace_completeness": 0.99, "min_token_accuracy": 0.99},
    )
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "fault:safety-stop.json" in outcome["missing"]


def test_recovery_outcome_rejects_overload_artifact_errors(tmp_path: Path) -> None:
    phases = _recovery_phases(tmp_path)
    settings = {"tolerance_ratio": 0.1, "recovery_window_seconds": 2}
    thresholds = _thresholds()

    # Normal overload threshold miss without artifact_errors still passes.
    phases["overload"][1]["evaluation"] = {"verdict": "FAIL"}
    ok_outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert ok_outcome["verdict"] == "PASS"

    # Corrupt overload artifact_errors must force INCONCLUSIVE.
    phases["overload"][1]["artifact_errors"] = {"run-summary.json": "corrupt"}
    bad_outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert bad_outcome["verdict"] == "INCONCLUSIVE"
    assert "overload:run-summary.json" in bad_outcome["missing"]


def test_write_fault_handles_recursion_error_in_fault_results(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    r_bad = tmp_path / "run-bad"
    (r_bad / "measurement").mkdir(parents=True)
    (r_bad / "measurement" / "fault-results.json").write_text(
        "[" * 1500 + "]" * 1500, encoding="utf-8"
    )
    items = [
        (
            r_bad / "run-result.json",
            {"version": "optimized", "scenario": "fault", "summary": {}},
        )
    ]
    out = aggregate_report.write_fault(
        results,
        items,
        {"repetitions_per_case": 2},
        {"min_http_success_rate": 0.99, "min_trace_completeness": 0.99, "min_token_accuracy": 0.99},
    )
    assert out["optimized"]["verdict"] == "INCONCLUSIVE"
    assert (results / "fault-report.md").is_file()


def _valid_fault_run(tmp_path: Path, **run_overrides: Any) -> tuple[Path, dict[str, Any]]:
    run_path = tmp_path / "fault-run" / "run-result.json"
    _write_fault_results(run_path)
    run: dict[str, Any] = {
        "version": "optimized",
        "scenario": "fault",
        "summary": _summary(),
    }
    run.update(run_overrides)
    return run_path, run


def test_fault_outcome_harness_exit_code_gate(tmp_path: Path) -> None:
    settings = {"repetitions_per_case": 1}
    thresholds = _thresholds()

    # Missing harness_exit_code remains backward-compatible for old archives.
    run_path, run = _valid_fault_run(tmp_path / "missing")
    assert campaign_evidence.fault_outcome(run_path, run, settings, thresholds)["verdict"] == "PASS"

    # Explicit non-zero harness_exit_code -> FAIL.
    run_path, run = _valid_fault_run(tmp_path / "nonzero", harness_exit_code=1)
    outcome = campaign_evidence.fault_outcome(run_path, run, settings, thresholds)
    assert outcome["verdict"] == "FAIL"
    assert "fault:harness_exit_code" in outcome["failed"]
    assert outcome["missing"] == []

    # evaluation.failed containing "harness_exit_code" -> FAIL.
    run_path, run = _valid_fault_run(
        tmp_path / "eval-failed",
        harness_exit_code=0,
        evaluation={"verdict": "FAIL", "failed": ["harness_exit_code"]},
    )
    outcome = campaign_evidence.fault_outcome(run_path, run, settings, thresholds)
    assert outcome["verdict"] == "FAIL"
    assert "fault:harness_exit_code" in outcome["failed"]

    # Malformed harness_exit_code (bool / str) -> INCONCLUSIVE.
    for bad_code in (True, False, "1", 1.5, None):
        run_path, run = _valid_fault_run(tmp_path / f"bad-{type(bad_code).__name__}", harness_exit_code=bad_code)
        outcome = campaign_evidence.fault_outcome(run_path, run, settings, thresholds)
        assert outcome["verdict"] == "INCONCLUSIVE"
        assert "fault:harness_exit_code" in outcome["missing"]

    # harness_exit_code=1 + artifact_errors -> INCONCLUSIVE with both populated.
    run_path, run = _valid_fault_run(
        tmp_path / "both",
        harness_exit_code=1,
        artifact_errors={"safety-stop.json": "corrupt"},
    )
    outcome = campaign_evidence.fault_outcome(run_path, run, settings, thresholds)
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "fault:safety-stop.json" in outcome["missing"]
    assert "fault:harness_exit_code" in outcome["failed"]


def test_recovery_outcome_overload_harness_and_evaluation_gates(tmp_path: Path) -> None:
    settings = {"tolerance_ratio": 0.1, "recovery_window_seconds": 2}
    thresholds = _thresholds()

    # Missing harness_exit_code (old archives) + legitimate overload FAIL -> PASS.
    phases = _recovery_phases(tmp_path / "compat")
    assert campaign_evidence.recovery_outcome(phases, settings, thresholds)["verdict"] == "PASS"

    # Explicit harness_exit_code=0 + legitimate overload FAIL -> PASS.
    phases = _recovery_phases(tmp_path / "ok")
    phases["overload"][1]["harness_exit_code"] = 0
    assert campaign_evidence.recovery_outcome(phases, settings, thresholds)["verdict"] == "PASS"

    # Explicit overload harness_exit_code=1 -> FAIL.
    phases = _recovery_phases(tmp_path / "nonzero")
    phases["overload"][1]["harness_exit_code"] = 1
    outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert outcome["verdict"] == "FAIL"
    assert "overload:harness_exit_code" in outcome["failed"]
    assert outcome["missing"] == []

    # overload evaluation.failed containing "harness_exit_code" -> FAIL.
    phases = _recovery_phases(tmp_path / "eval-failed")
    phases["overload"][1]["harness_exit_code"] = 0
    phases["overload"][1]["evaluation"] = {"verdict": "FAIL", "failed": ["harness_exit_code"]}
    outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert outcome["verdict"] == "FAIL"
    assert "overload:harness_exit_code" in outcome["failed"]

    # Malformed overload harness_exit_code -> INCONCLUSIVE.
    for bad_code in (True, "1", None):
        phases = _recovery_phases(tmp_path / f"bad-{bad_code}")
        phases["overload"][1]["harness_exit_code"] = bad_code
        outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
        assert outcome["verdict"] == "INCONCLUSIVE"
        assert "overload:harness_exit_code" in outcome["missing"]

    # overload harness_exit_code=1 + artifact_errors -> INCONCLUSIVE with both populated.
    phases = _recovery_phases(tmp_path / "both")
    phases["overload"][1]["harness_exit_code"] = 1
    phases["overload"][1]["artifact_errors"] = {"run-summary.json": "corrupt"}
    outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "overload:run-summary.json" in outcome["missing"]
    assert "overload:harness_exit_code" in outcome["failed"]

    # overload evaluation.verdict == "INCONCLUSIVE" (without artifact_errors) -> INCONCLUSIVE.
    phases = _recovery_phases(tmp_path / "inconclusive")
    phases["overload"][1]["harness_exit_code"] = 0
    phases["overload"][1]["evaluation"] = {"verdict": "INCONCLUSIVE"}
    outcome = campaign_evidence.recovery_outcome(phases, settings, thresholds)
    assert outcome["verdict"] == "INCONCLUSIVE"
    assert "overload_evaluation" in outcome["missing"]


def test_audit_campaign_rejects_fault_and_overload_harness_exit_code(tmp_path: Path) -> None:
    campaign_data, items, capacities, recovery, faults, regression = _formal_evidence(
        resolution=1, max_qps=1, fail_qps=2, duration=1, warmup=0
    )
    settings_recovery = {"tolerance_ratio": 0.1, "recovery_window_seconds": 2}
    settings_fault = {"repetitions_per_case": 1}
    thresholds = _thresholds()

    # Baseline fault with harness_exit_code=1 -> fault_outcome FAIL -> audit_campaign rejects.
    fault_path, fault_run = _valid_fault_run(tmp_path / "fault", harness_exit_code=1, version="baseline")
    faults_with_fail = dict(faults)
    faults_with_fail["baseline"] = campaign_evidence.fault_outcome(
        fault_path, fault_run, settings_fault, thresholds
    )
    assert faults_with_fail["baseline"]["verdict"] == "FAIL"
    issues = campaign_evidence.audit_campaign(
        campaign_data, items, capacities, recovery, faults_with_fail, regression
    )
    assert "baseline fault run did not pass" in issues

    # Baseline recovery overload with harness_exit_code=1 -> recovery_outcome FAIL -> audit_campaign rejects.
    phases = _recovery_phases(tmp_path / "recovery")
    phases["overload"][1]["harness_exit_code"] = 1
    recovery_with_fail = dict(recovery)
    recovery_with_fail[("baseline", 1)] = campaign_evidence.recovery_outcome(
        phases, settings_recovery, thresholds
    )
    assert recovery_with_fail[("baseline", 1)]["verdict"] == "FAIL"
    issues = campaign_evidence.audit_campaign(
        campaign_data, items, capacities, recovery_with_fail, faults, regression
    )
    assert "baseline recovery rep 1 did not pass" in issues


def test_write_fault_two_versions_renders_healthy_and_artifact_error_rows(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()

    r_ok = tmp_path / "run-ok"
    _write_fault_results(r_ok / "run-result.json")
    r_bad = tmp_path / "run-bad"
    (r_bad / "measurement").mkdir(parents=True)
    (r_bad / "measurement" / "fault-results.json").write_text("{corrupt", encoding="utf-8")

    items = [
        (r_ok / "run-result.json", {"version": "baseline", "scenario": "fault", "summary": _summary()}),
        (r_bad / "run-result.json", {"version": "optimized", "scenario": "fault", "summary": {}}),
    ]
    out = aggregate_report.write_fault(
        results,
        items,
        {"repetitions_per_case": 1},
        _thresholds(),
    )
    assert out["baseline"]["verdict"] == "PASS"
    assert out["optimized"]["verdict"] == "INCONCLUSIVE"
    report = (results / "fault-report.md").read_text(encoding="utf-8")
    assert "| baseline | invalid_json | 1 | True | True | 100.00%/100.00% | PASS |" in report
    assert "| optimized | _artifact_error | — | — | — | —/— | INCONCLUSIVE |" in report


def _stage_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stages: tuple[tuple[str, str], ...],
) -> tuple[dict[str, Any], Path, int]:
    pid = os.getpid()
    _ensure_proc(monkeypatch, pid)
    data = _campaign_config(tmp_path)
    data["smoke"] = {"qps": 10, "duration_seconds": 1}

    class FakeTracer:
        def __init__(self, *_: Any) -> None:
            pass

        def __enter__(self) -> int:
            return pid

        def __exit__(self, *_: Any) -> None:
            pass

    monkeypatch.setattr(run_campaign, "QUICK_STAGES", stages)
    monkeypatch.setattr(run_campaign, "TracerProcess", FakeTracer)
    return data, tmp_path / "results", pid


def test_execute_stages_resume_skips_healthy_and_reruns_corrupt_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, results, _ = _stage_harness(
        tmp_path,
        monkeypatch,
        stages=(("baseline", "smoke"), ("optimized", "smoke")),
    )
    calls: list[str] = []
    corrupt_optimized = True

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        version = output.parent.parent.parent.name
        calls.append(version)
        if version == "optimized" and corrupt_optimized:
            (output / "run-summary.json").write_bytes(b'{"broken":')
        else:
            (output / "run-summary.json").write_text(
                json.dumps(_summary(10.0)), encoding="utf-8"
            )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    run_campaign.execute_stages(data, results, "quick", False, 1.0)
    assert calls == ["baseline", "optimized"]
    state = json.loads((results / "runner-state.json").read_text(encoding="utf-8"))
    assert state["completed_stages"] == ["baseline:smoke"]

    # Second run with --resume: healthy baseline skips, corrupt optimized re-runs.
    corrupt_optimized = False
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == ["optimized"]
    state = json.loads((results / "runner-state.json").read_text(encoding="utf-8"))
    assert state["completed_stages"] == ["baseline:smoke", "optimized:smoke"]

    # Third run with --resume: both stages are healthy and skipped.
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == []


def test_execute_stages_resume_reverifies_runner_state_against_artifact_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, results, _ = _stage_harness(
        tmp_path,
        monkeypatch,
        stages=(("baseline", "smoke"),),
    )
    calls: list[str] = []
    corrupt = True

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        calls.append("baseline")
        if corrupt:
            (output / "run-summary.json").write_bytes(b'{"broken":')
        else:
            (output / "run-summary.json").write_text(
                json.dumps(_summary(10.0)), encoding="utf-8"
            )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)
    run_campaign.execute_stages(data, results, "quick", False, 1.0)

    # Simulate stale/corrupt runner-state.json that erroneously marks baseline:smoke completed.
    state_path = results / "runner-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["completed_stages"] = ["baseline:smoke"]
    state_path.write_text(json.dumps(state), encoding="utf-8")

    corrupt = False
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == ["baseline"]
    updated_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert updated_state["completed_stages"] == ["baseline:smoke"]


@pytest.mark.parametrize("returncode", [0, 1, campaign.SAFETY_EXIT_CODE])
@pytest.mark.parametrize("corrupt_safety", [False, True])
@pytest.mark.parametrize("fail_write_json", [False, True])
def test_execute_stages_safety_stop_takes_priority_and_halts_next_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    corrupt_safety: bool,
    fail_write_json: bool,
) -> None:
    data, results, _ = _stage_harness(
        tmp_path,
        monkeypatch,
        stages=(("baseline", "smoke"), ("optimized", "smoke")),
    )
    dispatched: list[str] = []

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        version = output.parent.parent.parent.name
        dispatched.append(version)
        (output / "run-summary.json").write_text(
            json.dumps(_summary(10.0)), encoding="utf-8"
        )
        if corrupt_safety:
            (output / "safety-stop.json").write_bytes(b'{"reason":')
        else:
            (output / "safety-stop.json").write_text(
                json.dumps({"reason": "min_free_disk_gb"}), encoding="utf-8"
            )
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)
    if fail_write_json:
        def boom_write_json(path: Path, payload: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(campaign, "write_json", boom_write_json)

    expected = "unreadable safety-stop\\.json" if corrupt_safety else "min_free_disk_gb"
    with pytest.raises(RuntimeError, match=expected):
        run_campaign.execute_stages(data, results, "quick", False, 1.0)

    assert dispatched == ["baseline"]
    assert not (results / "runner-state.json").exists()


def test_execute_stages_resume_does_not_reuse_stopped_fail_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, results, _ = _stage_harness(
        tmp_path,
        monkeypatch,
        stages=(("baseline", "smoke"), ("optimized", "smoke")),
    )
    calls: list[str] = []
    stop_optimized = True

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        version = output.parent.parent.parent.name
        calls.append(version)
        (output / "run-summary.json").write_text(
            json.dumps(_summary(10.0)), encoding="utf-8"
        )
        if version == "optimized" and stop_optimized:
            (output / "safety-stop.json").write_text(
                json.dumps({"reason": "min_free_disk_gb"}), encoding="utf-8"
            )
            return SimpleNamespace(returncode=campaign.SAFETY_EXIT_CODE)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    # First call: baseline passes, optimized hits safety stop (exit 75, FAIL).
    with pytest.raises(RuntimeError, match="min_free_disk_gb"):
        run_campaign.execute_stages(data, results, "quick", False, 1.0)
    assert calls == ["baseline", "optimized"]

    opt_result_path = (
        results / "runs" / "smoke" / "optimized" / "qps-10" / "rep-1" / "run-result.json"
    )
    stopped_result = json.loads(opt_result_path.read_text(encoding="utf-8"))
    assert stopped_result["harness_exit_code"] == campaign.SAFETY_EXIT_CODE
    assert stopped_result["evaluation"]["verdict"] == "FAIL"
    assert "safety_stop" in stopped_result["summary"]

    # Second call with --resume: healthy baseline PASS skips cleanly, stopped FAIL/exit-75 reruns.
    stop_optimized = False
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == ["optimized"]

    resumed_result = json.loads(opt_result_path.read_text(encoding="utf-8"))
    assert resumed_result["harness_exit_code"] == 0
    assert resumed_result["evaluation"]["verdict"] == "PASS"
    assert "safety_stop" not in resumed_result["summary"]
    assert list(results.glob("incomplete/smoke/optimized/qps-10/rep-1-*/run-result.json"))


def test_execute_stages_resume_reuses_clean_fail_and_inconclusive_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, results, _ = _stage_harness(
        tmp_path,
        monkeypatch,
        stages=(("baseline", "smoke"), ("optimized", "smoke")),
    )
    calls: list[str] = []

    def fake_run(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        version = output.parent.parent.parent.name
        calls.append(version)
        if version == "baseline":
            payload = {**_summary(10.0), "http_success_rate": 0.5}
        else:
            payload = {k: v for k, v in _summary(10.0).items() if k != "token_accuracy"}
        (output / "run-summary.json").write_text(json.dumps(payload), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", fake_run)

    run_campaign.execute_stages(data, results, "quick", False, 1.0)
    assert calls == ["baseline", "optimized"]

    base_result = json.loads(
        (results / "runs" / "smoke" / "baseline" / "qps-10" / "rep-1" / "run-result.json").read_text(
            encoding="utf-8"
        )
    )
    opt_result = json.loads(
        (results / "runs" / "smoke" / "optimized" / "qps-10" / "rep-1" / "run-result.json").read_text(
            encoding="utf-8"
        )
    )
    assert base_result["harness_exit_code"] == 0
    assert base_result["evaluation"]["verdict"] == "FAIL"
    assert opt_result["harness_exit_code"] == 0
    assert opt_result["evaluation"]["verdict"] == "INCONCLUSIVE"

    # Second call with --resume: clean exit-0 FAIL and INCONCLUSIVE checkpoints are reused.
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == []


def test_completed_run_rejects_failed_nonzero_malformed_and_safety_stop_checkpoints(
    tmp_path: Path,
) -> None:
    identity = campaign.run_identity("baseline", "smoke", "qps-10", 10, 1, 0, 1)
    base = {
        **identity,
        "harness_exit_code": 0,
        "summary": _summary(10.0),
        "evaluation": {"verdict": "PASS"},
    }
    path = tmp_path / "run-result.json"

    for verdict in ("PASS", "FAIL", "INCONCLUSIVE"):
        healthy = {**base, "evaluation": {"verdict": verdict}}
        path.write_text(json.dumps(healthy), encoding="utf-8")
        assert campaign.completed_run(path, identity) == healthy

    bad_cases = [
        {**base, "evaluation": {"verdict": "UNKNOWN"}},
        {**base, "evaluation": {"verdict": None}},
        {**base, "evaluation": {}},
        {**base, "artifact_errors": ["run-summary.json: corrupt"]},
        {**base, "harness_exit_code": campaign.SAFETY_EXIT_CODE},
        {**base, "harness_exit_code": 1},
        {**base, "harness_exit_code": False},
        {**base, "harness_exit_code": "0"},
        {k: v for k, v in base.items() if k != "harness_exit_code"},
        {**base, "summary": {**base["summary"], "safety_stop": {"reason": "disk"}}},
    ]
    for payload in bad_cases:
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert campaign.completed_run(path, identity) is None


@pytest.mark.parametrize("scenario", ["smoke", "metrics_off"])
@pytest.mark.parametrize(
    "damage", ["missing", "different-slot", "wrong-identity", "invalid-exit", "stop-marker"]
)
def test_completed_single_probe_rechecks_expected_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, damage: str
) -> None:
    data, results, _ = _stage_harness(
        tmp_path, monkeypatch, stages=(("baseline", scenario), ("optimized", scenario))
    )
    calls: list[str] = []

    def probe(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        calls.append(output.parent.parent.parent.name)
        (output / "run-summary.json").write_text(json.dumps(_summary(10.0)), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(campaign.subprocess, "run", probe)
    run_campaign.execute_stages(data, results, "quick", False, 1.0)
    assert calls == ["baseline", "optimized"]
    stage = results / "runs" / scenario
    relative = Path("qps-10/rep-1/run-result.json")
    good = stage / "baseline" / relative
    expected = stage / "optimized" / relative
    original = good.read_bytes()
    if damage == "missing":
        expected.unlink()
    elif damage == "different-slot":
        decoy = stage / "optimized/qps-99/rep-1/run-result.json"
        decoy.parent.mkdir(parents=True)
        expected.rename(decoy)
    else:
        saved = json.loads(expected.read_text(encoding="utf-8"))
        if damage == "wrong-identity":
            saved["version"] = "baseline"
        elif damage == "invalid-exit":
            saved["harness_exit_code"] = False
        else:
            saved["summary"]["safety_stop"] = {"reason": "disk"}
        expected.write_text(json.dumps(saved), encoding="utf-8")

    # Explicit resume keeps its previous policy: revisit only the invalid stage.
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == ["optimized"]
    assert good.read_bytes() == original
    repaired = json.loads(expected.read_text(encoding="utf-8"))
    assert repaired["version"] == "optimized"
    assert type(repaired["harness_exit_code"]) is int
    assert repaired["harness_exit_code"] == 0
    assert "safety_stop" not in repaired["summary"]
    calls.clear()
    run_campaign.execute_stages(data, results, "quick", True, 1.0)
    assert calls == []


def test_nonzero_single_probe_does_not_mark_stage_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, results, _ = _stage_harness(tmp_path, monkeypatch, stages=(("baseline", "smoke"),))

    def probe(command: list[str], **_: object) -> SimpleNamespace:
        output = Path(command[command.index("--output-dir") + 1])
        output.mkdir(parents=True, exist_ok=True)
        (output / "run-summary.json").write_text(json.dumps(_summary(10.0)), encoding="utf-8")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(campaign.subprocess, "run", probe)
    run_campaign.execute_stages(data, results, "quick", False, 1.0)
    state = json.loads((results / "runner-state.json").read_text(encoding="utf-8"))
    assert state["completed_stages"] == []
    recorded = results / "runs/smoke/baseline/qps-10/rep-1/run-result.json"
    assert json.loads(recorded.read_text(encoding="utf-8"))["harness_exit_code"] == 1
