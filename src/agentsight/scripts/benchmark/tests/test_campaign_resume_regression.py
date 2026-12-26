"""Run the formal resume path with a completed load checkpoint and real aggregation."""

import contextlib
import sys
from pathlib import Path

import pytest

from test_campaign_evidence import (
    campaign_evidence,
    complete_formal_evidence,
    summary,
    thresholds,
    write_recovery_artifacts,
)
from test_campaign_runner import campaign_data, run_campaign


def seed_completed_campaign(results: Path, config_root: Path) -> Path:
    document = campaign_data(config_root)
    partial, items, capacities, _, _, regression = complete_formal_evidence(1)
    for key, values in partial.items():
        document[key].update(values)
    document["recovery"]["recovery_window_seconds"] = 2
    document["fault"]["repetitions_per_case"] = 1
    document["thresholds"].update(thresholds())
    config = config_root / "campaign.json"
    run_campaign.write_json(config, document)
    for version, value in capacities.items():
        run_campaign.write_json(results / f"capacity-{version}.json", value)
    for _, item in items:
        version = item["version"]
        scenario = item["scenario"]
        path = (
            results
            / "runs"
            / scenario
            / version
            / item.get("label", "fault")
            / "rep-1"
            / "run-result.json"
        )
        item.setdefault("summary", summary())
        if scenario == "recovery":
            item["started_at_unix"] = 0
            item["evaluation"] = {
                "verdict": "FAIL" if item["label"] == "overload" else "PASS"
            }
            if item["label"] == "recover":
                write_recovery_artifacts(path)
        elif scenario == "fault":
            run_campaign.write_json(
                path.parent / "measurement/fault-results.json",
                {
                    "outcomes": {
                        name: {"handled": 1} for name in campaign_evidence.FAULT_CASES
                    },
                    "server_healthy_after": True,
                    "sse_truncation_verified": True,
                    "process_alive_before": True,
                    "process_alive_after": True,
                },
            )
        run_campaign.write_json(path, item)
    run_campaign.write_json(results / "regression.json", regression)
    run_campaign.write_json(
        results / "runner-state.json",
        {
            "schema_version": 1,
            "mode": "formal",
            "completed_stages": [f"{a}:{b}" for a, b in run_campaign.FORMAL_STAGES],
        },
    )
    return config


@pytest.mark.parametrize(
    "publish_partial", [False, True], ids=["before-first-check", "after-failed-check"]
)
def test_resumed_report_uses_only_checks_from_this_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish_partial: bool
) -> None:
    results = tmp_path / "results"
    config = seed_completed_campaign(results, tmp_path / "config")
    record = results / "regression.json"
    complete = run_campaign.read_json(record)
    partial = dict(complete, checks=[dict(complete["checks"][0], exit_code=17)])
    monkeypatch.setattr(run_campaign, "preflight_issues", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        run_campaign, "BenchmarkServer", lambda *args: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_campaign.py",
            "--campaign",
            str(config),
            "--results",
            str(results),
            "--mode",
            "formal",
            "--resume",
        ],
    )
    attempts = iter([partial if publish_partial else None, complete])
    run_command = run_campaign.run_command

    def run_with_regression(label: str, command: list[str], cwd: Path) -> None:
        if label != "full regression":
            return run_command(label, command, cwd)
        evidence = next(attempts)
        if evidence is not None:
            run_campaign.write_json(record, evidence)
        if evidence != complete:
            raise RuntimeError("current regression failed")

    monkeypatch.setattr(run_campaign, "run_command", run_with_regression)
    assert run_campaign.main() == 1
    assert run_campaign.read_json(results / "final-summary.json")["verdict"] != "PASS"
    markdown = (results / "final-report.md").read_text(encoding="utf-8")
    assert ("0/1" if publish_partial else "0/0") in markdown
    if publish_partial:
        assert run_campaign.read_json(record)["checks"] == partial["checks"]

    assert run_campaign.main() == 0
    assert run_campaign.read_json(results / "final-summary.json")["verdict"] == "PASS"
    assert "4/4" in (results / "final-report.md").read_text(encoding="utf-8")
