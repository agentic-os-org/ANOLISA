# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Report joins must work for ce-runner batch output.

``ce_runner.batch_runner`` writes trial entries with a ``trace_file`` key
(while native claw-eval writes ``trace``); ``generate_trial_reports.py``
keys the per-trial reports by the trace-file basename. The analysis
scripts must join on whichever key the trial carries.
"""

import importlib
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TRACE_NAME = "T001zh_email_triage_8a61ea06.jsonl"
TRACE_PATH = f"traces/{TRACE_NAME}"
OTHER_TRACE = "T001zh_email_triage_ffffffff.jsonl"
TRACE_CASES = [
    pytest.param({"trace_file": TRACE_PATH}, True, id="batch"),
    pytest.param({"trace": TRACE_PATH}, True, id="native"),
    pytest.param({"trace": None, "trace_file": TRACE_PATH}, True, id="null-native"),
    pytest.param({"trace": "", "trace_file": TRACE_PATH}, True, id="empty-native"),
    pytest.param({"trace": "traces/  ", "trace_file": TRACE_PATH}, True, id="blank-native"),
    pytest.param({"trace": TRACE_PATH, "trace_file": OTHER_TRACE}, True, id="native-first"),
    pytest.param({"trace": ["bad"], "trace_file": TRACE_PATH}, True, id="invalid-native"),
    pytest.param({}, False, id="missing"),
    pytest.param({"trace": None, "trace_file": 12}, False, id="invalid-batch"),
]


def _batch_task(traces: dict[str, object]) -> list:
    return [{
        "task_id": "T001zh_email_triage",
        "task_name": "Email Triage",
        "difficulty": "easy",
        "avg_score": 0.32,
        "pass_at_1": 0.0,
        "pass_hat_k": 0.0,
        "avg_passed": False,
        "trials": [{
            "trial": 1,
            "task_score": 0.32,
            "passed": False,
            "completion": 0.3,
            "robustness": 0.4,
            "communication": 0.2,
            "safety": 1.0,
            "error": None,
            "wall_time_s": 12.5,
            **traces,
        }],
    }]


def _reports() -> dict:
    return {
        TRACE_NAME: {
            "status": "fail",
            "failure_classification": {
                "category": "incorrect_execution",
                "key_reason_zh": "missed the important flag",
            },
        },
    }


@pytest.mark.parametrize(
    "script,builder", [("analyze", "build_summary_table"), ("summarize_results", "build_table")]
)
@pytest.mark.parametrize("traces,matched", TRACE_CASES)
def test_trial_table_joins_report(
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    builder: str,
    traces: dict[str, object],
    matched: bool,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    build_table = getattr(importlib.import_module(script), builder)
    header, row = build_table(_batch_task(traces), _reports())

    assert row[header.index("Trial ID")] == ("8a61ea06" if matched else "")
    assert row[header.index("Failure Reason")] == (
        "incorrect_execution | missed the important flag" if matched else "N/A"
    )


@pytest.mark.parametrize("traces,matched", TRACE_CASES)
def test_structured_trial_joins_same_report(
    monkeypatch: pytest.MonkeyPatch, traces: dict[str, object], matched: bool
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from analyze import build_structured_data

    data = build_structured_data(_batch_task(traces), _reports(), "fixture")
    trial = data["tasks"][0]["trials"][0]
    assert trial["trial_id"] == ("8a61ea06" if matched else "")
    if matched:
        assert trial["failure_category"] == "incorrect_execution"
        assert trial["failure_reason"] == "missed the important flag"
    else:
        assert "failure_category" not in trial
        assert "failure_reason" not in trial
