"""Exercise the copyable example through its public stdio interface."""

import json
from pathlib import Path
import subprocess
import sys
import unittest


def call(**fields: object) -> dict:
    message = {"api_version": "aw-provider/v1alpha2", "request_id": "call", **fields}
    provider = Path(__file__).resolve().parents[1] / "provider.py"
    result = subprocess.run(
        [sys.executable, str(provider)], input=json.dumps(message), text=True,
        capture_output=True, timeout=5, check=True,
    )
    return json.loads(result.stdout)


def invoke(api: str, model: str, effects: list[str]) -> dict:
    return call(
        method="invoke",
        operation="check",
        config={"allow": {"responses": ["primary"]}},
        input_digest="a" * 64,
        allowed_effects=effects,
        event={
            "name": "model.before_request",
            "model_request": {"api": api, "model": model},
        },
    )


class Policy(unittest.TestCase):
    def test_api_scoped_allowlist_and_fallback(self) -> None:
        for api, model, blocked in [
            ("responses", "primary", False),
            ("responses", "fallback", True),
            ("chat-completions", "primary", True),
        ]:
            reply = invoke(api, model, ["observe", "block"])
            self.assertEqual(reply["input_digest"], "a" * 64)
            self.assertEqual([item["type"] for item in reply["effects"]], ["block"] if blocked else [])

    def test_observe_only_step_still_evaluates_the_allowlist(self) -> None:
        reply = invoke("responses", "primary", ["observe"])
        self.assertEqual(reply["status"], "ok")
        self.assertEqual(reply["input_digest"], "a" * 64)
        self.assertEqual(reply["effects"], [])

    def test_denial_needs_block_admission(self) -> None:
        reply = invoke("responses", "fallback", ["observe"])
        self.assertEqual(reply["status"], "error")
        self.assertEqual(reply["error_code"], "model_policy.unsupported")

    def test_invalid_configuration(self) -> None:
        for allow in [{}, {"custom": ["primary"]}, {"responses": "primary"}]:
            reply = call(method="validate_config", config={"allow": allow})
            self.assertEqual(reply["status"], "error")
