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

"""Exercise OpenClaw usage selection through the JSONL session reader."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session


def _turn(outer: object, nested: object, **message: str) -> dict[str, Any]:
    return {
        "type": "message",
        "usage": outer,
        "message": {"role": "assistant", "usage": nested, **message},
    }


def _read(*events: dict[str, Any]) -> dict[str, Any] | None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return reconstruct_openclaw_jsonl_session(path)


class UsageMetadataEnvelopeTests(unittest.TestCase):
    def _trace(self, *events: dict[str, Any]) -> dict[str, Any]:
        trace = _read(*events)
        if trace is None:
            self.fail("Expected a session with at least one measured turn")
        return trace

    def test_metadata_keeps_the_nested_turn_and_its_labels(self) -> None:
        nested = {"input": 31, "output": 12, "model": "inner", "provider": "nested", "cost": 0.25}
        for outer, model, provider in (
            ({}, "inner", "nested"),
            (None, "inner", "nested"),
            ({"model": "outer"}, "outer", "nested"),
            ({"provider": "host"}, "inner", "host"),
            ({"model": "outer", "provider": "host"}, "outer", "host"),
            ({"model": "  ", "provider": ""}, "inner", "nested"),
            ({"model": "outer", "provider": "   "}, "outer", "nested"),
            ({"provider": "\t"}, "inner", "nested"),
            ({"provider": " host "}, "inner", " host "),
            ({"requestId": "abc", "duration": 42}, "inner", "nested"),
        ):
            with self.subTest(outer=outer):
                trace = self._trace(_turn(outer, nested))
                self.assertEqual(trace["llm_turn_count"], 1)
                self.assertEqual((trace["total_input_tokens"], trace["total_output_tokens"]), (31, 12))
                self.assertEqual(trace["total_cost"], 0.25)
                self.assertEqual(trace["models"], [model])
                self.assertEqual(trace["providers"], [provider])
                (step,) = trace["steps"]
                self.assertEqual((step["model"], step["provider"]), (model, provider))

    def test_whitespace_provider_falls_back_to_nested_label(self) -> None:
        nested = {"input": 31, "output": 12, "provider": "nested"}
        for blank in (" ", "   ", "\t", "\n", "\r\n"):
            with self.subTest(blank=repr(blank)):
                trace = self._trace(_turn({"model": "outer", "provider": blank}, nested))
                self.assertEqual(trace["providers"], ["nested"])
                self.assertEqual(trace["steps"][0]["provider"], "nested")

    def test_linked_session_counts_only_the_active_nested_turn(self) -> None:
        discarded = _turn({"model": "old"}, {"input": 99, "provider": "unused"})
        active = _turn({"model": "outer", "provider": "\t"}, {"input": 31, "output": 12, "provider": "inner"})
        trace = self._trace(
            {"type": "message", "id": "root", "parentId": None, "message": {"role": "user"}},
            {**discarded, "id": "discarded", "parentId": "root"},
            {**active, "id": "active", "parentId": "root"},
        )
        (step,) = trace["steps"]
        self.assertEqual(step["event_id"], "active")
        self.assertEqual((trace["total_input_tokens"], trace["total_output_tokens"]), (31, 12))
        self.assertEqual(trace["models"], ["outer"])
        self.assertEqual(trace["providers"], ["inner"])

    def test_record_and_message_labels_precede_usage_labels(self) -> None:
        outer = {"model": "outer", "provider": "outer-host"}
        nested = {"prompt_tokens": 7, "model": "inner", "provider": "inner-host"}
        event = _turn(outer, nested, model="message", provider="message-host")
        trace = self._trace(event, {**event, "modelId": "record", "provider": "record-host"})
        self.assertEqual(trace["models"], ["message", "record"])
        self.assertEqual(trace["providers"], ["message-host", "record-host"])
        self.assertEqual(trace["total_input_tokens"], 14)

    def test_one_outer_counter_selects_the_whole_record(self) -> None:
        nested = {"input": 31, "output": 12, "cost": 1, "model": "unused", "provider": "unused"}
        for key, value, field in (
            ("input", 0, "input_tokens"),
            ("prompt", 5, "input_tokens"),
            ("completion_tokens", 3, "output_tokens"),
            ("cached_tokens", 2, "cache_read_tokens"),
            ("cacheWrite", 4, "cache_write_tokens"),
            ("reasoning_tokens", 6, "reasoning_tokens"),
            ("totalTokens", 8, "total_tokens"),
        ):
            with self.subTest(key=key):
                trace = self._trace(_turn({key: value}, nested))
                (step,) = trace["steps"]
                self.assertEqual(step[field], value)
                self.assertEqual(trace["total_input_tokens"], value if field == "input_tokens" else 0)
                self.assertEqual(trace["total_output_tokens"], value if field == "output_tokens" else 0)
                self.assertIsNone(trace["total_cost"])
                self.assertEqual(trace["models"], [])
                self.assertEqual(trace["providers"], [])

    def test_cost_alone_takes_precedence_including_zero(self) -> None:
        for key, cost in (("cost", 0), ("estimated_cost", 0.5), ("estimatedCost", 0.25)):
            with self.subTest(key=key):
                trace = self._trace(_turn({key: cost}, {"input": 31, "output": 12, "cost": 1}))
                self.assertEqual(trace["total_cost"], cost)
                self.assertEqual((trace["total_input_tokens"], trace["total_output_tokens"]), (0, 0))

    def test_invalid_outer_cost_does_not_switch_measurement_sources(self) -> None:
        nested = {"input": 31, "cost": 1}
        self.assertIsNone(_read(_turn({"cost": True}, nested)))
        trace = self._trace(_turn({"cost": True, "estimatedCost": 0.25}, nested))
        self.assertEqual(trace["total_cost"], 0.25)
        self.assertEqual(trace["total_input_tokens"], 0)

    def test_overflowing_total_keeps_finite_step_costs(self) -> None:
        trace = self._trace(_turn({"cost": 1e308}, {}), _turn({"estimatedCost": 1e308}, {}))
        self.assertIsNone(trace["total_cost"])
        self.assertEqual([step["cost"] for step in trace["steps"]], [1e308, 1e308])
        json.dumps(trace, allow_nan=False)

    def test_nested_zero_and_cost_only_turns_still_count(self) -> None:
        trace = self._trace(
            _turn({"model": "first"}, {"total_tokens": 0}),
            _turn({"provider": "host"}, {"estimatedCost": 0.125}),
        )
        self.assertEqual(trace["llm_turn_count"], 2)
        self.assertEqual(trace["total_reported_tokens"], 0)
        self.assertEqual(trace["total_cost"], 0.125)
        first, second = trace["steps"]
        self.assertNotIn("cost", first)
        self.assertEqual(second["cost"], 0.125)

    def test_metadata_alone_never_creates_a_step(self) -> None:
        for nested in (None, [], {}, {"provider": "host"}, {"tokens": 100, "duration": 1}):
            with self.subTest(nested=nested):
                self.assertIsNone(_read(_turn({"model": "outer"}, nested)))

    def test_mixed_session_counts_each_assistant_turn_once(self) -> None:
        trace = self._trace(
            _turn({"model": "ignored"}, {"input": 99}, role="user"),
            _turn({"model": "first"}, {"prompt": 7, "completion": 3, "cost": 0.5}),
            _turn({"model": "ignored"}, {"provider": "ignored"}),
            _turn({"input": 5, "model": "second"}, {"input": 99, "output": 99, "cost": 1}),
            _turn({"requestId": "last"}, {"output": 2, "cacheRead": 4, "reasoningTokens": 1}),
        )
        self.assertEqual(trace["total_steps"], 3)
        self.assertEqual(trace["llm_turn_count"], 3)
        self.assertEqual(trace["models"], ["first", "second"])
        self.assertEqual(trace["providers"], [])
        self.assertEqual([step["model"] for step in trace["steps"]], ["first", "second", None])
        self.assertEqual(trace["total_input_tokens"], 12)
        self.assertEqual(trace["total_output_tokens"], 5)
        self.assertEqual(trace["total_cache_read_tokens"], 4)
        self.assertEqual(trace["total_reasoning_tokens"], 1)
        self.assertEqual(trace["total_cost"], 0.5)
