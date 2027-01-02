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

import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "python" / "gen_fixtures.py"
SPEC = importlib.util.spec_from_file_location("tokenless_gen_fixtures", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
gen_fixtures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gen_fixtures)


class GenFixturesTests(unittest.TestCase):
    def test_write_emits_lf_bytes_and_reports_byte_count(self):
        payload = {"text": "中文", "items": [1, 2]}
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with redirect_stdout(io.StringIO()) as output:
                    gen_fixtures._write("sample.json", payload)
                data = (fixtures / "sample.json").read_bytes()
        expected = (
            json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        ).encode("utf-8")
        self.assertEqual(data, expected)
        self.assertNotIn(b"\r\n", data)
        self.assertIn(f"({len(expected)} bytes)", output.getvalue())
        self.assertNotIn(
            f"({len(expected.decode('utf-8'))} bytes)", output.getvalue()
        )

    def test_write_creates_missing_parent_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "nested" / "fixtures"
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with redirect_stdout(io.StringIO()):
                    gen_fixtures._write("sample.json", {"ok": True})
            self.assertEqual(
                json.loads((fixtures / "sample.json").read_text(encoding="utf-8")),
                {"ok": True},
            )

    def test_write_replaces_existing_file_without_temp_leftovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            fixtures.mkdir()
            target = fixtures / "sample.json"
            target.write_bytes(b"old\r\n")
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with redirect_stdout(io.StringIO()):
                    gen_fixtures._write("sample.json", {"fresh": "数据"})
            self.assertEqual(
                target.read_bytes(),
                (
                    json.dumps(
                        {"fresh": "数据"},
                        indent=2,
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                ).encode("utf-8"),
            )
            self.assertEqual([path.name for path in fixtures.iterdir()], ["sample.json"])

    def test_write_keeps_target_and_removes_temp_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            fixtures.mkdir()
            target = fixtures / "sample.json"
            target.write_bytes(b"previous\n")
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with mock.patch("os.replace", side_effect=OSError("replace failed")):
                    with self.assertRaises(OSError):
                        gen_fixtures._write("sample.json", {"new": True})
            self.assertEqual(target.read_bytes(), b"previous\n")
            self.assertEqual([path.name for path in fixtures.iterdir()], ["sample.json"])

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits")
    def test_write_preserves_existing_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            fixtures.mkdir()
            target = fixtures / "sample.json"
            target.write_bytes(b"old\n")
            target.chmod(0o640)
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with redirect_stdout(io.StringIO()):
                    gen_fixtures._write("sample.json", {"fresh": True})
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertEqual([path.name for path in fixtures.iterdir()], ["sample.json"])

    def test_cleanup_failure_does_not_mask_replace_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            fixtures.mkdir()
            target = fixtures / "sample.json"
            target.write_bytes(b"previous\n")
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with mock.patch("os.replace", side_effect=OSError("replace failed")):
                    with mock.patch.object(
                        Path, "unlink", side_effect=PermissionError("unlink failed")
                    ):
                        with self.assertRaisesRegex(OSError, "replace failed"):
                            gen_fixtures._write("sample.json", {"new": True})
            self.assertEqual(target.read_bytes(), b"previous\n")

    def test_write_keeps_target_when_serialization_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            fixtures.mkdir()
            target = fixtures / "sample.json"
            target.write_bytes(b"previous\n")
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with self.assertRaises(TypeError):
                    gen_fixtures._write("sample.json", {"bad": object()})
            self.assertEqual(target.read_bytes(), b"previous\n")
            self.assertEqual([path.name for path in fixtures.iterdir()], ["sample.json"])

    def test_main_writes_all_canonical_fixtures_with_lf(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures = Path(tmp) / "fixtures"
            with mock.patch.object(gen_fixtures, "FIXTURES_DIR", fixtures):
                with redirect_stdout(io.StringIO()) as output:
                    gen_fixtures.main()
            self.assertEqual(output.getvalue().count("wrote "), 4)
            documents = {}
            for name in (
                "records.json",
                "record_reduction.json",
                "tool_response.json",
                "schema_search.json",
            ):
                data = (fixtures / name).read_bytes()
                self.assertNotIn(b"\r\n", data)
                self.assertTrue(data.endswith(b"\n"))
                documents[name] = json.loads(data.decode("utf-8"))
            self.assertEqual(len(documents["records.json"]), 1000)
            self.assertEqual(len(documents["record_reduction.json"]), 64)
            self.assertEqual(
                len(documents["tool_response.json"]["results"]),
                gen_fixtures.TOOL_RESPONSE_ITEMS,
            )
            self.assertEqual(
                documents["schema_search.json"]["function"]["name"], "search_code"
            )

    def test_builders_are_deterministic_and_mark_middle_anomaly(self):
        first = gen_fixtures.build_records()
        second = gen_fixtures.build_records()
        self.assertEqual(first, second)
        self.assertEqual(len(first), gen_fixtures.RECORD_COUNT)
        for index, record in enumerate(first):
            self.assertEqual(record["id"], index)
            self.assertEqual(record["status"], "ok" if index % 2 == 0 else "pending")
        reduction = gen_fixtures.build_record_reduction()
        self.assertEqual(len(reduction), gen_fixtures.RECORD_REDUCTION_ITEMS)
        self.assertEqual(reduction[31]["status"], "failed")
        self.assertEqual(reduction[31]["latency_ms"], 10_000)
        for index, record in enumerate(reduction):
            if index != 31:
                self.assertEqual(record["status"], "ok")


if __name__ == "__main__":
    unittest.main()
