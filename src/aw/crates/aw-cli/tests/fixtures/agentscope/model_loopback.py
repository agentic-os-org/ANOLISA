"""Correlate synthetic concurrent prompts with the exact Chat Completions bytes."""

from collections import Counter
from hashlib import sha256
import json


class ModelLoopback:
    def __init__(self):
        self.received = []
        self.expected = {}

    async def record(self, request):
        body = await request.read()
        data = json.loads(body)
        digest = sha256(body).hexdigest()
        self.received.append({"model": data["model"], "body_sha256": digest})
        # Both Agents share the same model and configuration. Only the prompt
        # marker changes. Reconstruct the rejected sibling's bytes independently.
        if b"request-pair-allow" in body:
            assert body.count(b"request-pair-allow") == 1
            denied = body.replace(b"request-pair-allow", b"request-pair-deny")
            self.expected = {"pair-allow": digest, "pair-deny": sha256(denied).hexdigest()}
        return data

    def assert_pair(self, checks):
        assert set(self.expected) == {"pair-allow", "pair-deny"}
        deliveries = Counter((row["model"], row["body_sha256"]) for row in self.received)
        observed = sorted((session, row["model"], row["body_sha256"],
                           deliveries[row["model"], row["body_sha256"]])
                          for session, row in checks)
        assert observed == [
            ("pair-allow", "allowed", self.expected["pair-allow"], 1),
            ("pair-deny", "allowed", self.expected["pair-deny"], 0),
        ], observed
