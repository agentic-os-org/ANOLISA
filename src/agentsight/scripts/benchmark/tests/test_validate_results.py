from __future__ import annotations

import json
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "single_run"))

import validate_results


@pytest.mark.parametrize(
    ("observations", "complete", "correct", "captured_total"),
    [
        ([("pending", 37)], 0, 0, None),
        ([("error", 37)], 0, 0, None),
        ([("pending", 37), ("complete", 99)], 1, 0, 99),
        ([("complete", 99), ("pending", 37)], 1, 0, 99),
        ([("pending", 99), ("complete", 37)], 1, 1, 37),
        ([("pending", None), ("complete", 37)], 1, 1, 37),
        ([("pending", 37), ("complete", None)], 1, 0, None),
    ],
)
def test_token_accuracy_requires_completed_observations(
    observations: list[tuple[str, int | None]],
    complete: int,
    correct: int,
    captured_total: int | None,
) -> None:
    expected = {"bench-1"}
    report = validate_results.make_report(
        expected, expected, {"bench-1": observations}, 37
    )

    assert report["complete"] == complete
    assert report["captured_total_tokens"] == captured_total
    assert report["token_correct"] == correct
    assert report["token_accuracy"] == float(correct)


def test_streaming_pending_count_cannot_validate_incorrect_completion(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "agentsight.db"
    with sqlite3.connect(db_path) as connection:
        connection.executescript("""
            CREATE TABLE genai_events (
                id INTEGER PRIMARY KEY,
                call_id TEXT,
                status TEXT,
                total_tokens INTEGER
            );
            INSERT INTO genai_events VALUES (1, 'bench-1', 'pending', 37);
            """)
    captured, genai_id, token_rowid, pending = (
        validate_results.load_captured_incremental(db_path, "bench-", None, 0, 0, set())
    )
    assert pending == {1}

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE genai_events SET status = 'complete', total_tokens = 99 WHERE id = 1"
        )
    incremental, _, _, pending = validate_results.load_captured_incremental(
        db_path, "bench-", None, genai_id, token_rowid, pending
    )
    validate_results.merge_captured(captured, incremental)
    assert pending == set()
    assert captured == {"bench-1": [("pending", 37), ("complete", 99)]}

    report = validate_results.make_report({"bench-1"}, {"bench-1"}, captured, 37)
    assert report["completeness_ratio"] == 1.0
    assert report["captured_total_tokens"] == 99
    assert report["token_correct"] == 0
    assert report["token_accuracy"] == 0.0


def test_capture_status_marks_capacity_rejection_and_incomplete_reasons() -> None:
    rejected = json.dumps(
        {"metadata": {"incomplete": "true", "abandon_reason": "capacity_rejected"}}
    )
    incomplete = json.dumps({"metadata": {"abandon_reason": "over_budget"}})

    assert (
        validate_results.capture_status("complete", rejected)
        == "rejected:capacity_rejected"
    )
    assert validate_results.capture_status("complete", incomplete) == "incomplete:over_budget"
    assert validate_results.capture_status("complete", None) == "complete"


def test_nested_user_content_does_not_mark_capture_incomplete() -> None:
    event = json.dumps(
        {
            "metadata": {"request_id": "req-1"},
            "request": {
                "messages": [
                    {
                        "content": {
                            "metadata": {
                                "abandon_reason": "capacity_rejected",
                                "incomplete": True,
                            }
                        }
                    }
                ]
            },
        }
    )
    assert validate_results.capture_status("complete", event) == "complete"


def test_make_report_separates_rejections_conflicts_and_unexplained_loss() -> None:
    captured = {
        "bench-1": [("complete", 20)],
        "bench-2": [("rejected:capacity_rejected", None)],
        "bench-3": [("complete", 20), ("incomplete:over_budget", None)],
    }
    expected = {"bench-1", "bench-2", "bench-3", "bench-4"}

    report = validate_results.make_report(expected, expected - {"bench-4"}, captured, 20)

    assert report["complete"] == 2
    assert report["rejected"] == 1
    assert report["conflicts"] == 1
    assert report["admitted_sent"] == 3
    assert report["admitted_completeness"] == pytest.approx(2 / 3)
    assert report["unexplained_loss"] == 1
    assert report["completeness_ratio"] == 0.5


def test_capacity_rejected_metrics_sum_states_and_ignore_other_reasons(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.prom"
    baseline.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 1',
                'agentsight_http_conn_removed_total{state="request_body_pending",reason="capacity_rejected"} 2',
                'agentsight_http_conn_removed_total{reason="other",state="admission"} 99',
            ]
        )
        + "\n"
    )
    metrics = tmp_path / "internal-metrics.prom"
    metrics.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 2',
                'agentsight_http_conn_removed_total{state="request_body_pending",reason="capacity_rejected"} 4',
                'agentsight_http_conn_removed_total{reason="other",state="admission"} 99',
            ]
        )
        + "\n"
    )
    assert validate_results.load_capacity_rejected_events(metrics, baseline) == 3


@pytest.mark.parametrize(
    "before",
    [
        'agentsight_http_conn_removed_total { reason = "capacity_rejected", state = "a}b", }',
        '{"agentsight_http_conn_removed_total","state"="a}b",reason="capacity_rejected"}',
    ],
)
def test_capacity_rejected_metrics_match_equivalent_labels(
    tmp_path: Path, before: str
) -> None:
    baseline = tmp_path / "before.prom"
    metrics = tmp_path / "after.prom"
    baseline.write_text(f"{before} 7\n", encoding="utf-8")
    metrics.write_text(
        'agentsight_http_conn_removed_total{state="a}b",reason="capacity_rejected",zone=""} 8\n',
        encoding="utf-8",
    )
    assert validate_results.load_capacity_rejected_events(metrics, baseline) == 1


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("9007199254740992", "9007199254740993", 1),
        ("9007199254740993", "9.007199254740994e15", 1),
        ("9007199254740993", "9007199254740992", None),
        (str(2**64 - 2), str(2**64 - 1), 1),
        ("0", str(2**64), None),
        ("7 -9223372036854775808", "8.0 +9223372036854775807", 1),
        ("0 -9223372036854775809", "2", None),
        ("0", "2 9223372036854775808", None),
        ("-1e-400", "2", None),
        ("1_000", "1001", 1),
        ("0", "2_", None),
        ("0", "NaN", None),
        ("0", "1e999999999999", None),
    ],
)
def test_capacity_counter_preserves_exact_deltas(
    tmp_path: Path, before: str, after: str, expected: int | None
) -> None:
    prefix = 'agentsight_http_conn_removed_total{reason="capacity_rejected"} '
    baseline = tmp_path / "before.prom"
    metrics = tmp_path / "after.prom"
    baseline.write_text(f"{prefix}{before}\n", encoding="utf-8")
    metrics.write_text(f"{prefix}{after}\n", encoding="utf-8")
    assert validate_results.load_capacity_rejected_events(metrics, baseline) == expected


@pytest.mark.parametrize("signed", ["baseline", "final", "both"])
def test_capacity_metrics_include_the_first_sample_after_a_utf8_bom(
    tmp_path: Path, signed: str
) -> None:
    baseline = tmp_path / "before.prom"
    metrics = tmp_path / "after.prom"
    counter = 'agentsight_http_conn_removed_total{reason="capacity_rejected"}'
    baseline.write_text(
        f"{counter} 7\n", encoding="utf-8" if signed == "final" else "utf-8-sig"
    )
    metrics.write_text(
        f"{counter} 8\n", encoding="utf-8" if signed == "baseline" else "utf-8-sig"
    )
    assert validate_results.load_capacity_rejected_events(metrics, baseline) == 1


@pytest.mark.parametrize("snapshot", ["baseline", "final"])
def test_capacity_metrics_handle_inaccessible_snapshot_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot: str
) -> None:
    monkeypatch.delenv("AGENTSIGHT_METRICS_FILE", raising=False)
    requests = tmp_path / "requests.jsonl"
    baseline = tmp_path / "internal-metrics-baseline.prom"
    metrics = tmp_path / "internal-metrics.prom"
    counter = 'agentsight_http_conn_removed_total{reason="capacity_rejected"}'
    baseline.write_text(f"{counter} 7\n", encoding="utf-8")
    metrics.write_text(f"{counter} 8\n", encoding="utf-8")
    inaccessible = baseline if snapshot == "baseline" else metrics
    is_file = Path.is_file

    def check_file(path: Path) -> bool:
        if path == inaccessible:
            raise PermissionError(path)
        return is_file(path)

    monkeypatch.setattr(Path, "is_file", check_file)
    assert validate_results.load_capacity_rejected_events(metrics, baseline) is None
    if snapshot == "baseline":
        assert validate_results.resolve_metrics_baseline(requests, None) is None
    else:
        assert validate_results.resolve_metrics_path(requests, None) is None


def test_capacity_rejected_metrics_require_a_baseline(tmp_path: Path) -> None:
    metrics = tmp_path / "internal-metrics.prom"
    metrics.write_text(
        'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 6\n'
    )
    assert validate_results.load_capacity_rejected_events(metrics) is None


def test_capacity_rejected_metrics_reject_counter_reset(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.prom"
    baseline.write_text(
        'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 7\n'
    )
    metrics = tmp_path / "internal-metrics.prom"
    metrics.write_text(
        'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 6\n'
    )
    assert validate_results.load_capacity_rejected_events(metrics, baseline) is None


@pytest.mark.parametrize(
    ("after_lines", "expected_state"),
    [
        (
            ['agentsight_http_conn_removed_total{state="admission",reason="capacity_rejected"} 8'],
            "http2_stream",
        ),
        (
            ['agentsight_http_conn_removed_total{state="admission",reason="capacity_rejected"} 6'],
            "http2_stream",
        ),
        (
            ['agentsight_http_conn_removed_total{reason="idle_timeout",state="admission"} 1'],
            "admission",
        ),
    ],
)
def test_capacity_rejected_metrics_reject_disappeared_positive_series(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    after_lines: list[str],
    expected_state: str,
) -> None:
    baseline = tmp_path / "before.prom"
    baseline.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 6',
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="http2_stream"} 4',
            ]
        )
        + "\n"
    )
    metrics = tmp_path / "after.prom"
    metrics.write_text("\n".join(after_lines) + "\n")

    with caplog.at_level(logging.WARNING):
        assert validate_results.load_capacity_rejected_events(metrics, baseline) is None

    assert "run attribution is unavailable" in caplog.text
    assert expected_state in caplog.text


def test_capacity_rejected_metrics_allow_disappeared_zero_and_new_series(
    tmp_path: Path,
) -> None:
    baseline = tmp_path / "before.prom"
    baseline.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 6',
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="http2_stream"} 0',
            ]
        )
        + "\n"
    )
    metrics = tmp_path / "after.prom"
    metrics.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{state="admission",reason="capacity_rejected"} 8',
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="request_body_pending"} 3',
            ]
        )
        + "\n"
    )

    assert validate_results.load_capacity_rejected_events(metrics, baseline) == 5


def test_main_reports_null_capacity_rejected_when_positive_series_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    baseline = tmp_path / "before.prom"
    baseline.write_text(
        "\n".join(
            [
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="admission"} 6',
                'agentsight_http_conn_removed_total{reason="capacity_rejected",state="http2_stream"} 4',
            ]
        )
        + "\n"
    )
    metrics = tmp_path / "after.prom"
    metrics.write_text(
        'agentsight_http_conn_removed_total{state="admission",reason="capacity_rejected"} 8\n'
    )
    requests = tmp_path / "requests.jsonl"
    requests.write_text('{"request_id":"one","http_status":200}\n')
    callbacks = tmp_path / "callbacks.tsv"
    callbacks.write_bytes(b"T\tone\t200\t10\t1\n")
    output = tmp_path / "report.json"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_results.py",
            "--load-results",
            str(requests),
            "--request-log",
            str(requests),
            "--ffi-events",
            str(callbacks),
            "--expected-total-tokens",
            "10",
            "--metrics-baseline",
            str(baseline),
            "--metrics-file",
            str(metrics),
            "--output",
            str(output),
        ],
    )
    with caplog.at_level(logging.WARNING):
        exit_code = validate_results.main()

    assert exit_code == 0
    report = json.loads(output.read_text())
    assert report["capacity_rejected_events"] is None
    assert report["complete"] == 1
    assert report["token_correct"] == 1
    assert "run attribution is unavailable" in caplog.text


@pytest.mark.parametrize(
    "contents",
    [
        "",
        'agentsight_http_conn_removed_total{reason="capacity_rejected"} nope\n',
    ],
)
def test_capacity_rejected_metrics_invalid_or_missing_falls_back(
    tmp_path: Path, contents: str
) -> None:
    metrics = tmp_path / "internal-metrics.prom"
    baseline = tmp_path / "baseline.prom"
    baseline.write_text(
        'agentsight_http_conn_removed_total{reason="capacity_rejected"} 0\n'
    )
    if contents:
        metrics.write_text(contents)
    assert validate_results.load_capacity_rejected_events(metrics, baseline) is None


@pytest.mark.parametrize("snapshot", ["baseline", "final"])
@pytest.mark.parametrize(
    "damage",
    [
        "duplicate",
        "empty-label",
        "repeated-name",
        "partial-label",
        "truncated",
        "timestamp",
        "fraction",
        "invalid-utf8",
    ],
)
def test_main_keeps_missing_requests_visible_with_an_invalid_capacity_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    snapshot: str,
    damage: str,
) -> None:
    baseline = tmp_path / "before.prom"
    metrics = tmp_path / "after.prom"
    counter = "agentsight_http_conn_removed_total"
    labels = 'reason="capacity_rejected",state="admission"'
    reversed_labels = 'state="admission",reason="capacity_rejected"'
    baseline.write_text(f"{counter}{{{labels}}} 0\n", encoding="utf-8")
    metrics.write_text(f"{counter}{{{labels}}} 2\n", encoding="utf-8")
    damaged = baseline if snapshot == "baseline" else metrics
    if damage in ("duplicate", "empty-label"):
        if damage == "empty-label":
            reversed_labels += ',zone=""'
        count = 0 if snapshot == "baseline" else 1
        damaged.write_text(
            f"{counter}{{{labels}}} {count}\n{counter}{{{reversed_labels}}} {count}\n",
            encoding="utf-8",
        )
    elif damage in ("repeated-name", "partial-label"):
        extra = 'reason="capacity_rejected"' if damage == "repeated-name" else "zone"
        count = 0 if snapshot == "baseline" else 2
        damaged.write_text(f"{counter}{{{labels},{extra}}} {count}\n", encoding="utf-8")
    elif damage in ("timestamp", "fraction"):
        if damage == "timestamp":
            sample = "0 broken" if snapshot == "baseline" else "2 broken"
        else:
            sample = "1e-400" if snapshot == "baseline" else "1.99999999999999999"
        damaged.write_text(f"{counter}{{{labels}}} {sample}\n", encoding="utf-8")
    elif damage == "truncated":
        damaged.write_text(f"{counter}{{{labels}", encoding="utf-8")
    else:
        damaged.write_bytes(damaged.read_bytes() + b"# damaged snapshot: \xff\n")

    requests = tmp_path / "requests.jsonl"
    requests.write_text(
        "".join(
            json.dumps({"request_id": request_id, "http_status": 200}) + "\n"
            for request_id in ("one", "missing-a", "missing-b")
        ),
        encoding="utf-8",
    )
    callbacks = tmp_path / "callbacks.tsv"
    callbacks.write_bytes(b"T\tone\t200\t10\t1\n")
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_results.py",
            "--load-results",
            str(requests),
            "--request-log",
            str(requests),
            "--ffi-events",
            str(callbacks),
            "--expected-total-tokens",
            "10",
            "--metrics-baseline",
            str(baseline),
            "--metrics-file",
            str(metrics),
            "--output",
            str(output),
        ],
    )
    with caplog.at_level(logging.WARNING):
        assert validate_results.main() == 1

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["complete"] == report["token_correct"] == 1
    assert report["capacity_rejected_events"] is None
    assert report["rejected"] == 0
    assert report["unexplained_loss"] == 2
    assert report["admitted_completeness"] == pytest.approx(1 / 3)
    assert "run attribution is unavailable" in caplog.text.lower()


@pytest.mark.parametrize(
    ("count", "rejected_ids", "expected_rejected", "expected_loss", "expected_completeness"),
    [
        (None, 2, 2, 0, 1.0),
        (6, 2, 2, 0, 1.0),
        (20, 2, 2, 0, 1.0),
        (None, 0, 0, 2, 0.75),
        (1, 0, 1, 1, pytest.approx(6 / 7)),
        (2, 3, 2, 0, 1.0),
    ],
)
def test_apply_capacity_rejected_metrics_clamps_aggregate(
    count: int | None,
    rejected_ids: int,
    expected_rejected: int,
    expected_loss: int,
    expected_completeness: float,
) -> None:
    report = {"sent": 8, "complete": 6, "rejected_request_count": rejected_ids}
    validate_results.apply_capacity_rejected_metrics(report, count)
    assert report["rejected"] == expected_rejected
    assert report["unexplained_loss"] == expected_loss
    assert report["admitted_completeness"] == expected_completeness


@pytest.mark.parametrize("status", ["capacity_rejected", "rejected:capacity_rejected"])
def test_capacity_rejection_conflicts_with_completion(status: str) -> None:
    request_id = "bench-1"
    ids = {request_id}
    report = validate_results.make_report(
        ids, ids, {request_id: [("complete", 20), (status, None)]}, 20
    )
    assert report["conflicts"] == 1
    assert report["rejected"] == 0
    assert report["admitted_sent"] == 1
    assert not validate_results._validation_passed(report, 1.0)


def test_validation_rejects_conflicting_capture_evidence() -> None:
    report = validate_results.make_report(
        {"bench-1"},
        {"bench-1"},
        {"bench-1": [("complete", 20), ("incomplete:over_budget", None)]},
        20,
    )
    assert report["conflicts"] == 1
    assert report["completeness_ratio"] == 1.0
    assert not validate_results._validation_passed(report, 0.999)


@pytest.mark.parametrize("streaming", [False, True], ids=["snapshot", "streaming"])
@pytest.mark.parametrize(
    ("totals", "conflicts", "correct", "captured_total", "exit_code"),
    [
        pytest.param((3, 20), 1, 0, None, 1, id="expected-last"),
        pytest.param((20, 3), 1, 0, None, 1, id="expected-first"),
        pytest.param((20, 20), 0, 1, 20, 0, id="identical-duplicates"),
        pytest.param((None, 20), 0, 1, 20, 0, id="unknown-and-correct"),
        pytest.param((3, 3), 0, 0, 3, 1, id="identical-incorrect"),
    ],
)
def test_cli_reports_conflicting_completed_totals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
    totals: tuple[int | None, int | None],
    conflicts: int,
    correct: int,
    captured_total: int | None,
    exit_code: int,
) -> None:
    db_path = tmp_path / "agentsight.db"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE genai_events (
                id INTEGER PRIMARY KEY,
                call_id TEXT,
                trace_id TEXT,
                status TEXT,
                total_tokens INTEGER
            )
            """)
        connection.executemany(
            "INSERT INTO genai_events VALUES (?, ?, 'bench-1', 'complete', ?)",
            [(index, f"capture-{index}", total) for index, total in enumerate(totals, 1)],
        )
    load_results = tmp_path / "load.jsonl"
    load_results.write_text('{"request_id":"bench-1","http_status":200}\n', encoding="utf-8")
    output = tmp_path / "report.json"
    arguments = [
        "validate_results.py",
        "--load-results",
        str(load_results),
        "--request-log",
        str(load_results),
        "--db",
        str(db_path),
        "--prefix",
        "bench-",
        "--expected-total-tokens",
        "20",
        "--min-completeness",
        "1",
        "--output",
        str(output),
    ]
    if streaming:
        marker = tmp_path / "done"
        marker.touch()
        arguments.extend(["--completion-marker", str(marker)])
    monkeypatch.setattr(sys, "argv", arguments)

    result = validate_results.main()

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["complete"] == 1
    assert report["conflicts"] == conflicts
    assert report["token_correct"] == correct
    assert report["token_accuracy"] == float(correct)
    assert report["captured_total_tokens"] == captured_total
    assert result == exit_code


def test_apply_capacity_rejected_metrics_defaults_missing_request_id_count() -> None:
    report = {"sent": 8, "complete": 6, "rejected": 0}

    validate_results.apply_capacity_rejected_metrics(report, 2)

    assert report["rejected_request_count"] == 0
    assert report["rejected"] == 2
    assert report["admitted_sent"] == 6
    assert report["admitted_completeness"] == 1.0
    assert report["unexplained_loss"] == 0


def test_resolve_metrics_path_prefers_cli_then_env_then_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_results = tmp_path / "agents.jsonl.gz"
    load_results.write_text("")
    explicit = tmp_path / "explicit.prom"
    explicit.write_text("")
    from_env = tmp_path / "env.prom"
    from_env.write_text("")
    sibling = tmp_path / "internal-metrics.prom"
    sibling.write_text("")
    monkeypatch.setenv("AGENTSIGHT_METRICS_FILE", str(from_env))

    assert validate_results.resolve_metrics_path(load_results, explicit) == explicit
    assert validate_results.resolve_metrics_path(load_results, None) == from_env

    monkeypatch.delenv("AGENTSIGHT_METRICS_FILE")
    assert validate_results.resolve_metrics_path(load_results, None) == sibling

    sibling.unlink()
    assert validate_results.resolve_metrics_path(load_results, None) is None


def test_resolve_metrics_baseline_prefers_cli_then_sibling(tmp_path: Path) -> None:
    load_results = tmp_path / "agents.jsonl.gz"
    load_results.write_text("")
    explicit = tmp_path / "explicit-baseline.prom"
    explicit.write_text("")
    sibling = tmp_path / "internal-metrics-baseline.prom"
    sibling.write_text("")

    assert validate_results.resolve_metrics_baseline(load_results, explicit) == explicit
    assert validate_results.resolve_metrics_baseline(load_results, None) == sibling

    sibling.unlink()
    assert validate_results.resolve_metrics_baseline(load_results, None) is None


def _seed_streaming_fixture(
    tmp_path: Path,
    *,
    request_id: str,
    timestamp_ns: int,
    table: str,
) -> tuple[Path, Path, Path]:
    db_path = tmp_path / "agentsight.db"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        if table == "genai_events":
            connection.execute(
                """
                CREATE TABLE genai_events (
                    id INTEGER PRIMARY KEY,
                    call_id TEXT,
                    status TEXT,
                    total_tokens INTEGER,
                    start_timestamp_ns INTEGER
                )
                """
            )
            connection.execute(
                "INSERT INTO genai_events VALUES (1, ?, 'complete', 37, ?)",
                (request_id, timestamp_ns),
            )
        else:
            connection.execute(
                """
                CREATE TABLE token_records (
                    request_id TEXT,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    timestamp_ns INTEGER
                )
                """
            )
            connection.execute(
                "INSERT INTO token_records VALUES (?, 20, 17, ?)",
                (request_id, timestamp_ns),
            )
    load_results = tmp_path / "load.jsonl"
    load_results.write_text(
        json.dumps({"request_id": request_id, "data": {"status": 200}}) + "\n",
        encoding="utf-8",
    )
    marker = tmp_path / "done.marker"
    marker.write_text("done\n", encoding="utf-8")
    return db_path, load_results, marker


@pytest.mark.parametrize("table", ["genai_events", "token_records"])
@pytest.mark.parametrize(
    ("prefix", "timestamp_ns", "matched"),
    [("", 90, 0), ("", 100, 1), ("run-2-", 90, 1)],
    ids=["historical", "at-cutoff", "prefixed-cross-clock"],
)
def test_streaming_timestamp_cutoff(
    tmp_path: Path, table: str, prefix: str, timestamp_ns: int, matched: int
) -> None:
    db_path, load_results, marker = _seed_streaming_fixture(
        tmp_path, request_id=f"{prefix}one", timestamp_ns=timestamp_ns, table=table
    )
    report = validate_results.wait_for_streaming_report(
        db_path,
        load_results,
        marker,
        prefix=prefix,
        expected_total_tokens=37,
        min_completeness=0.999,
        wait_seconds=0.0,
        poll_interval=0.01,
        since_ns=100,
    )
    assert report["matched"] == matched
    if matched:
        assert report["token_accuracy"] == 1.0
    assert validate_results._validation_passed(report, 0.999) == bool(matched)


def test_streaming_cli_rejects_since_ns_outside_sqlite_integer_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, load_results, marker = _seed_streaming_fixture(
        tmp_path, request_id="one", timestamp_ns=100, table="genai_events"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "validate_results.py",
            "--db",
            str(db_path),
            "--load-results",
            str(load_results),
            "--completion-marker",
            str(marker),
            "--since-ns",
            str(2**63),
        ],
    )
    with pytest.raises(SystemExit, match="signed 64-bit"):
        validate_results.main()
