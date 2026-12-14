"""Offline stdio tests for compress2file."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def call(method: str, **fields: object) -> dict:
    request = dict(
        api_version="aw-provider/v1alpha2", method=method, request_id="test", **fields
    )
    raw = subprocess.check_output(
        [sys.executable, str(ROOT / "provider.py")],
        input=json.dumps(request).encode(),
        timeout=5,
    )
    reply = json.loads(raw)
    for key in ("api_version", "request_id"):
        if reply[key] != request[key]:
            raise AssertionError(key)
    return reply


def identity(root: str, generation: str, task: str) -> dict:
    return {
        "instance": {"instance_id": root},
        "session": {"native_session_id": "session", "binding_generation": generation},
        "invocation": {"task_id": task},
    }


class ProviderTests(unittest.TestCase):
    def test_replay_across_task_scopes_keeps_the_session_binding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive"
            for root, generation, task in (
                ("root", "first", "scope-1"),
                ("root", "first", "scope-2"),
                ("other", "second", "scope-3"),
            ):
                response = call(
                    "invoke", config={"path": str(path)}, operation="append",
                    identity=identity(root, generation, task),
                    event={
                        "name": "compact.before", "agent": {"instance_id": task},
                        "session_id": "session",
                        "compaction": {"id": "same", "trigger": "manual"},
                    },
                    input_digest="sha256:" + "0" * 64, allowed_effects=["observe"],
                )
                self.assertEqual(response["status"], "ok")
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([row["task_id"] for row in rows], ["scope-1", "scope-2", "scope-3"])
            self.assertEqual([row["instance"] for row in rows], ["root", "root", "other"])
            self.assertEqual([row["binding_generation"] for row in rows], ["first", "first", "second"])
            self.assertTrue(all(row["session"] == "session" for row in rows))


    def test_manifest_and_config(self) -> None:
        manifest = json.loads((ROOT / "capabilities.json").read_text())
        binding = manifest["capabilities"]["save_context"]["bindings"][0]
        self.assertEqual(
            call("describe")["operations"],
            [{"name": binding["operation"], "events": [binding["event"]],
              "effects": binding["effects"]}],
        )
        for config in ({}, {"path": "relative"}, {"path": "/x", "extra": True}):
            self.assertEqual(call("validate_config", config=config)["status"], "error")

    def test_private_append_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive"
            config = {"path": str(path)}
            self.assertEqual(call("validate_config", config=config)["status"], "ok")
            self.assertFalse(path.exists())
            event = {
                "name": "compact.before",
                "agent": {"instance_id": "instance"},
                "session_id": "session",
                "compaction": {"id": "first", "trigger": "manual"},
                "native": {},
            }
            fields = dict(
                config=config, event=event, operation="append",
                identity=identity("root", "first", "instance"),
                input_digest="sha256:" + "0" * 64, allowed_effects=["observe"],
            )
            self.assertEqual(call("invoke", **fields)["input_digest"], fields["input_digest"])
            event["compaction"]["id"] = "second"
            event["compaction_context"] = {
                "scope": "selected", "messages": [{"text": "before"}]
            }
            self.assertEqual(call("invoke", **fields)["effects"], [{"type": "observe"}])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            first, second = map(json.loads, path.read_text().splitlines())
            self.assertIsNone(first["context"])
            self.assertEqual(second["context"], event["compaction_context"])
            link = path.with_suffix(".link")
            link.symlink_to(path)
            saved = path.read_bytes()
            config["path"] = str(link)
            self.assertEqual(call("invoke", **fields)["error_code"], "compress2file.write")
            config["path"] = str(path)
            path.chmod(0o644)
            self.assertEqual(call("invoke", **fields)["status"], "error")
            event["name"] = "compact.after"
            self.assertEqual(call("invoke", **fields)["error_code"], "compress2file.unsupported")
            self.assertEqual(path.read_bytes(), saved)
