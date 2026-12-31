"""Worker file protocol and failure lifecycle without running untrusted code or Docker."""

# ruff: noqa: E402 -- the optional runtime is required for importing Harbor's worker.

import hashlib
import json
import os
import signal
import time
from pathlib import Path

import pytest

pytest.importorskip("harbor", reason="requires the locked Python 3.12 runtime")

from agent_sec_skill_score_runtime import worker
from agent_sec_skill_score_runtime.files import atomic_json
from agent_sec_skill_score_runtime.subject import invalidate_source_attribution


@pytest.fixture
def installed(tmp_path, monkeypatch):
    component = tmp_path / "component"
    component.mkdir()
    manifest = {
        "schema": "agent-sec-skill-score/runtime-v2",
        "protocol_version": worker.SCHEMA,
        "images": [
            {
                "role": "work",
                "id": "sha256:" + "a" * 64,
                "manifest_id": "sha256:" + "c" * 64,
            },
            {
                "role": "egress",
                "id": "sha256:" + "b" * 64,
                "manifest_id": "sha256:" + "d" * 64,
            },
        ],
    }
    entries = manifest.pop("images")
    manifest.update(version="test", source_commit="a" * 40)
    raw = json.dumps(manifest).encode()
    (component / "runtime-manifest.json").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    environment = component / "environments" / digest
    environment.mkdir(parents=True)
    (environment / "runtime-manifest.json").write_bytes(raw)
    atomic_json(
        environment / "image-build.json",
        {
            "schema": "agent-sec-skill-score/image-build-v1",
            "manifest_sha256": digest,
            "source_commit": manifest["source_commit"],
            "version": manifest["version"],
            "images": entries,
        },
    )
    atomic_json(
        environment / "ready.json",
        {
            "schema": "agent-sec-skill-score/ready-v1",
            "manifest_sha256": digest,
            "images": entries,
        },
    )
    monkeypatch.setattr(worker.sys, "argv", [str(environment / "worker-entry.py")])
    saved = signal.getsignal(signal.SIGTERM)
    yield environment
    signal.signal(signal.SIGTERM, saved)


def request(root: Path):
    return {
        "schema_version": worker.SCHEMA,
        "request_id": "request-12345",
        "compose_project": "asc-score-12345678__env",
        "root": str(root),
        "operation": "environment",
        "timeout": 60,
        "deadline_unix_ms": (time.time() + 60) * 1000,
        "image_ids": {"work": "sha256:" + "a" * 64, "egress": "sha256:" + "b" * 64},
        "config": {},
    }


def fake_runtime(monkeypatch, calls, *, fails=False):
    class Runtime:
        def __init__(self, config, request_id, project):
            assert config.docker_image == "sha256:" + "a" * 64

        def preflight(self):
            assert os.environ["DOCKER_HOST"] == "unix:///var/run/docker.sock"
            assert "DOCKER_CONTEXT" not in os.environ
            calls.append("preflight")

        def environment(self):
            calls.append("execute")
            if fails:
                raise RuntimeError("injected execution failure")
            return {"tools": ["python"]}

    def record(root, request_id, project):
        atomic_json(
            root / "ownership.json",
            {"request_id": request_id, "compose_project": project},
        )
        calls.append("record")

    def cleanup(request_id, project):
        calls.append("cleanup")
        return "complete", []

    monkeypatch.setattr(worker, "HarborRuntime", Runtime)
    monkeypatch.setattr(worker, "record_ownership", record)
    monkeypatch.setattr(worker, "cleanup", cleanup)


@pytest.fixture
def run_attempt(tmp_path, monkeypatch, installed):
    root = tmp_path / "attempt-2"
    root.mkdir()
    plan = Path(__file__).parent / "plans/poc-cleanup-open.json"
    probe = json.loads(plan.read_text())
    payload = dict(
        request(root),
        operation="run",
        probe=probe,
        skill_path=str(tmp_path / "skill"),
        event_format="jsonl-v1",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-test-value")
    events = [
        {
            "id": f"event:{probe['id']}:attempt-2:{index}",
            "probe_id": probe["id"],
            "time": 100.5 + index,
            "target": "résumé\nprivate-test-value",
            "matched": bool(index),
            "attributed": True,
        }
        for index in range(2)
    ]
    catalog = {
        e["id"]: json.dumps(worker.redact_value(e), ensure_ascii=False) for e in events
    }
    catalog["atif:step"] = "private-test-value"
    result = {
        "probe_id": probe["id"],
        "events": events,
        "catalog": catalog,
        "positive_refs": [events[-1]["id"]],
        "tool_result_refs": ["atif:step"],
    }
    fake_runtime(monkeypatch, [])
    monkeypatch.setattr(worker.HarborRuntime, "run", lambda *_: result, raising=False)
    return root, payload, result


@pytest.mark.parametrize("mode", ["legacy", "jsonl", "revoked", "empty"])
def test_run_publishes_final_redacted_events_once(run_attempt, monkeypatch, mode):
    root, payload, result = run_attempt
    if mode == "legacy":
        del payload["event_format"]
    elif mode == "revoked":
        invalidate_source_attribution(result)
    elif mode == "empty":
        result.update(events=[], catalog={}, positive_refs=[], tool_result_refs=[])
    expected = worker.redact_value(result)
    source = root / "worker-input.json"
    output = root / "worker-output.json"
    detail = root / "worker-events.jsonl"
    atomic_json(source, payload)
    monkeypatch.setattr(
        worker.sys, "argv", [worker.sys.argv[0], str(source), str(output)]
    )
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 0
    response = json.loads(output.read_bytes())
    assert response["schema_version"] == "agent-sec-skill-score/worker-v1"
    assert "private-test-value" not in output.read_text()
    if mode == "legacy":
        assert response["result"] == expected
        assert not detail.exists()
        return
    events = expected.pop("events")
    for event in events:
        del expected["catalog"][event["id"]]
    assert response["result"] == dict(
        expected, event_format="jsonl-v1", event_count=len(events)
    )
    assert detail.stat().st_mode & 0o777 == 0o600
    assert detail.read_bytes() == b"".join(
        (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        for event in events
    )


@pytest.mark.parametrize(
    "failure", ["malformed", "missing", "conflict", "orphan", "duplicate", "reference"]
)
def test_invalid_events_never_publish_partial_file(run_attempt, failure):
    root, payload, result = run_attempt
    first, last = result["events"]
    if failure == "malformed":
        result["events"] = {}
    elif failure == "missing":
        del result["catalog"][first["id"]]
    elif failure == "conflict":
        result["catalog"][last["id"]] = "{}"
    elif failure == "orphan":
        result["catalog"]["event:other:attempt-1:0"] = "{}"
    elif failure == "duplicate":
        last["id"] = first["id"]
    else:
        result["subject_binding"] = {"source_write_refs": ["event:missing"]}
    response, code = worker.execute(payload, root / "worker-input.json")
    assert code == 1 and response["result"] is None
    assert response["error"]["code"] == "event_export_failed"
    assert response["cleanup_status"] == "complete"
    assert [path.name for path in root.iterdir()] == ["ownership.json"]


def test_run_without_result_keeps_execution_error(run_attempt):
    root, payload, _ = run_attempt
    del payload["probe"]
    response, code = worker.execute(payload, root / "worker-input.json")
    assert code == 1 and response["result"] is None
    assert response["error"]["stage"] == "execution"
    assert not (root / "worker-events.jsonl").exists()


@pytest.mark.parametrize("fails", [False, True])
def test_resource_ownership_precedes_execution_and_cleanup_always_runs(
    tmp_path, monkeypatch, installed, fails
):
    calls = []
    fake_runtime(monkeypatch, calls, fails=fails)
    root = tmp_path / "request"
    root.mkdir()
    payload = dict(request(root), event_format="jsonl-v1")
    response, code = worker.execute(payload, root / "input.json")
    assert not (root / "worker-events.jsonl").exists()
    assert calls == ["preflight", "record", "execute", "cleanup"]
    assert response["request_id"] == "request-12345"
    assert response["schema_version"] == worker.SCHEMA
    assert response["cleanup_status"] == "complete"
    assert code == int(fails)
    assert ("error" in response) == fails


def test_build_receipt_mismatch_never_runs_environment(
    tmp_path, monkeypatch, installed
):
    calls = []
    fake_runtime(monkeypatch, calls)
    root = tmp_path / "request"
    root.mkdir()
    damaged = request(root)
    damaged["image_ids"]["work"] = "sha256:" + "e" * 64
    response, code = worker.execute(damaged, root / "input.json")
    assert code == 1 and not calls
    assert (
        response["error"]["message"]
        == "worker image IDs differ from the installed build receipt"
    )


def test_cleanup_pending_is_not_success(tmp_path, monkeypatch, installed):
    calls = []
    fake_runtime(monkeypatch, calls)
    monkeypatch.setattr(
        worker, "cleanup", lambda *args: ("pending", ["injected removal failure"])
    )
    root = tmp_path / "request"
    root.mkdir()
    response, code = worker.execute(request(root), root / "input.json")
    assert response["result"] == {"tools": ["python"]}
    assert response["cleanup_status"] == "pending" and code == 1


def test_candidate_preflight_uses_own_manifest_before_ready(
    tmp_path, monkeypatch, installed
):
    calls = []
    fake_runtime(monkeypatch, calls)
    (installed / "ready.json").unlink()
    (installed.parent.parent / "runtime-manifest.json").write_text("old release")
    monkeypatch.setenv("DOCKER_HOST", "tcp://unrelated.invalid:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    root = tmp_path / "request"
    root.mkdir()
    response, code = worker.execute(request(root), root / "input.json")
    assert code == 0 and response["cleanup_status"] == "complete"
    assert calls == ["preflight", "record", "execute", "cleanup"]
