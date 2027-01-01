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

"""Tests for validating entries returned by result metadata collectors."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from swe_runner.agents import metadata as metadata_module
from swe_runner.agents.metadata import CollectedMetadata, collect_result_metadata


class TestMetadataEntries(TestCase):
    """Validate collector output before applying precedence to either mapping."""

    def test_common_session_omits_whitespace_without_editing_input(self) -> None:
        for value in ("", " ", "\t\n", "\u2003", "\xa0 \t"):
            with self.subTest(value=value):
                raw = {"session_id": value}
                with patch.object(metadata_module, "iter_metadata_collectors", return_value=()):
                    collected = collect_result_metadata(raw)

                self.assertEqual(collected, CollectedMetadata())
                self.assertEqual(raw, {"session_id": value})

    def test_invalid_names_do_not_hide_a_valid_neighbor(self) -> None:
        for key in (None, False, 7, b"name", ("pair",), "", " \t", "\u3000"):
            with self.subTest(key=key):
                entries: dict[Any, Any] = {key: "ignored", "valid": "value"}
                item = CollectedMetadata(entries, entries)
                merged = metadata_module._merge_collected_metadata([item])

                self.assertEqual(merged.instance_result_fields, {"valid": "value"})
                self.assertEqual(merged.run_metadata_mappings, {"valid": "value"})
                self.assertIn(key, entries)

    def test_invalid_values_are_omitted_without_coercion(self) -> None:
        for value in (None, 0, True, b"id", ["id"], {"id": "nested"}, " ", "\n"):
            with self.subTest(value=value):
                fields: dict[str, Any] = {"bad": value, "returncode": "0"}
                mappings: dict[str, Any] = {"bad_ids": value, "tags": "ok"}
                merged = metadata_module._merge_collected_metadata([CollectedMetadata(fields, mappings)])

                self.assertEqual(merged.instance_result_fields, {"returncode": "0"})
                self.assertEqual(merged.run_metadata_mappings, {"tags": "ok"})
                self.assertIs(fields["bad"], value)
                self.assertIs(mappings["bad_ids"], value)

    def test_invalid_override_does_not_erase_an_earlier_contribution(self) -> None:
        first = CollectedMetadata({"trace": "one"}, {"traces": "one"})
        for value in (None, 3, b"two", "", "  "):
            with self.subTest(value=value):
                fields: dict[str, Any] = {"trace": value, "tag": "new"}
                mappings: dict[str, Any] = {"traces": value, "tags": "new"}
                second = CollectedMetadata(fields, mappings)
                merged = metadata_module._merge_collected_metadata([first, second])

                self.assertEqual(merged.instance_result_fields, {"trace": "one", "tag": "new"})
                self.assertEqual(merged.run_metadata_mappings, {"traces": "one", "tags": "new"})

    def test_valid_override_after_an_invalid_entry_still_wins(self) -> None:
        for value in ("0", "Case", "é", " leading", "trailing "):
            with self.subTest(value=value):
                items = [
                    CollectedMetadata({"tag": "old"}, {"tags": "old"}),
                    CollectedMetadata({"tag": " "}, {"tags": ""}),
                    CollectedMetadata({"tag": value}, {"tags": value}),
                ]
                merged = metadata_module._merge_collected_metadata(items)

                self.assertEqual(merged.instance_result_fields, {"tag": value})
                self.assertEqual(merged.run_metadata_mappings, {"tags": value})

    def test_spaces_in_keys_and_values_are_significant(self) -> None:
        for name in ("tag ", " tag", "标签", "tag name"):
            with self.subTest(name=name):
                pairs = {name: "  some path  ", "tag": "other", " ": "blank key"}
                merged = metadata_module._merge_collected_metadata([CollectedMetadata(pairs, pairs)])

                expected = {name: "  some path  ", "tag": "other"}
                self.assertEqual(merged.run_metadata_mappings, expected)
                self.assertEqual(merged.instance_result_fields, expected)

    def test_invalid_field_does_not_block_an_independent_run_mapping(self) -> None:
        for instance_value, run_value in ((" ", "two"), ("two", "\t"), ("", "")):
            with self.subTest(instance=instance_value, run=run_value):
                first = CollectedMetadata({"tag": "one"}, {"tag": "one"})
                second = CollectedMetadata({"tag": instance_value}, {"tag": run_value})
                merged = metadata_module._merge_collected_metadata([first, second])

                self.assertEqual(merged.instance_result_fields["tag"], instance_value.strip() or "one")
                self.assertEqual(merged.run_metadata_mappings["tag"], run_value.strip() or "one")

    def test_non_mapping_containers_identify_the_broken_field(self) -> None:
        for field in ("instance_result_fields", "run_metadata_mappings"):
            for malformed in (None, 1, "bad", [], [("key", "value")]):
                with self.subTest(field=field, malformed=malformed):
                    kwargs: dict[str, Any] = {field: malformed}
                    item = CollectedMetadata(**kwargs)
                    with self.assertRaisesRegex(TypeError, field):
                        metadata_module._merge_collected_metadata([item])

    def test_reused_collector_buffer_is_read_before_the_next_collector(self) -> None:
        for name in ("instance_result_fields", "run_metadata_mappings"):
            with self.subTest(name=name):
                buffer = {"first": "kept"}
                first = Mock(return_value=CollectedMetadata(**{name: buffer}))

                def reuse_buffer(
                    _: Mapping[str, object], target: dict[str, str] = buffer, field: str = name
                ) -> CollectedMetadata:
                    target.clear()
                    target["second"] = "added"
                    return CollectedMetadata(**{field: target})

                with patch.object(metadata_module, "iter_metadata_collectors", return_value=(first, reuse_buffer)):
                    merged = collect_result_metadata({})

                self.assertEqual(getattr(merged, name), {"first": "kept", "second": "added"})
                self.assertEqual(buffer, {"second": "added"})

    def test_bad_container_stops_before_running_later_collectors(self) -> None:
        for name in ("instance_result_fields", "run_metadata_mappings"):
            with self.subTest(name=name):
                kwargs: dict[str, Any] = {name: None}
                broken = Mock(return_value=CollectedMetadata(**kwargs))
                later = Mock(return_value=CollectedMetadata())
                hooks = patch.object(metadata_module, "iter_metadata_collectors", return_value=(broken, later))
                with hooks, self.assertRaisesRegex(TypeError, name):
                    collect_result_metadata({})

                broken.assert_called_once()
                later.assert_not_called()

    def test_read_only_contributions_are_copied_into_independent_outputs(self) -> None:
        for value in ("case", "  padded  "):
            with self.subTest(value=value):
                shared = {"tag": value, "empty": " "}
                view = cast(Any, MappingProxyType(shared))
                merged = metadata_module._merge_collected_metadata([CollectedMetadata(view, view)])

                shared.clear()
                self.assertEqual(merged.instance_result_fields, {"tag": value})
                merged.instance_result_fields.clear()
                self.assertEqual(merged.run_metadata_mappings, {"tag": value})
