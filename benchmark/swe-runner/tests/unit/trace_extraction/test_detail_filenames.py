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

import csv
import json
from hashlib import sha256
from pathlib import Path

import pytest

from swe_runner.trace_extraction.export import _detail_filenames, write_trace_analysis_csvs


def _traces(root: Path, names: list[str]) -> None:
    for index, name in enumerate(names, start=1):
        directory = root / name
        # Case variants can share a directory. Keep both numbered traces and
        # the original IDs, just as the OpenClaw recorder does.
        directory.mkdir(parents=True, exist_ok=True)
        trace = {"source": "openclaw-jsonl", "issue_id": name, "session_id": name, "total_input_tokens": index}
        (directory / f"trace{index}.json").write_text(json.dumps(trace), encoding="utf-8")


def _details(output: Path) -> dict[str, list[dict[str, str]]]:
    result = {}
    for path in (output / "trace_details").glob("*.csv"):
        with path.open(encoding="utf-8", newline="") as source:
            result[path.name] = list(csv.DictReader(source))
    return result


@pytest.mark.parametrize("names", [["case one", "case_one"], ["甲乙", "丙丁"], ["Case_1", "case_1"]])
def test_distinct_case_details_survive_filename_collisions(tmp_path: Path, names: list[str]) -> None:
    root = tmp_path / "traces"
    output = tmp_path / "report"
    _traces(root, names)
    write_trace_analysis_csvs(root, output)
    details = _details(output)
    assert len(details) == len(names)
    assert len({name.casefold() for name in details}) == len(names)
    assert all(len(rows) == 1 for rows in details.values())
    assert {rows[0]["用例ID"]: int(rows[0]["总输入Token数"]) for rows in details.values()} == {
        name: index for index, name in enumerate(names, start=1)
    }


def test_allocation_is_stable_across_exports(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    output = tmp_path / "report"
    _traces(root, ["case one", "case_one", "ordinary-case"])
    write_trace_analysis_csvs(root, output)
    first = _details(output)
    write_trace_analysis_csvs(root, output)
    assert _details(output) == first
    assert len(first) == 3
    assert "ordinary-case.csv" in first


def test_generated_names_do_not_overwrite_an_ordinary_name(tmp_path: Path) -> None:
    digest = sha256(b"case one").hexdigest()[:12]
    ordinary = f"case_one-{digest}"
    root = tmp_path / "traces"
    output = tmp_path / "report"
    names = ["case one", "case_one", ordinary]
    _traces(root, names)
    write_trace_analysis_csvs(root, output)
    details = _details(output)
    assert len(details) == 3
    assert details[f"{ordinary}.csv"][0]["用例ID"] == ordinary
    assert sorted(rows[0]["用例ID"] for rows in details.values()) == sorted(names)


def test_detail_csvs_keep_distinct_instance_names(tmp_path: Path):
    root = tmp_path / "traces"
    output = tmp_path / "out"
    names = {"case 1", "case_1", "case+1", "case_1_2", "样例", "测量"}
    for name in names:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "trace.json").write_text("{}", encoding="utf-8")

    def export():
        write_trace_analysis_csvs(root, output)
        mapping = {}
        for path in (output / "trace_details").glob("*.csv"):
            with path.open(encoding="utf-8", newline="") as stream:
                (row,) = list(csv.reader(stream))[1:]
                mapping[path.name] = row[0]
        return mapping

    files = export()
    assert set(files.values()) == names
    assert files["case_1.csv"] == "case_1"
    assert files["case_1_2.csv"] == "case_1_2"
    assert export() == files


def test_names_handle_case_aliases_and_full_length_ids():
    prefix = "a" * 250
    ids = ["Case", "case", prefix + "+", prefix + " ", prefix + "_", prefix + "other"]
    files = _detail_filenames(ids)
    assert len({name.casefold() for name in files.values()}) == len(ids)
    assert all(len(name) <= 255 and name.endswith(".csv") for name in files.values())
    assert files == _detail_filenames(reversed(ids))


def test_detail_csv_reserves_untruncated_instance_name():
    exact = "case-" + "a" * 246
    longer = exact.capitalize() + "-v2"
    names = _detail_filenames([longer, exact])
    assert names[exact] == f"{exact}.csv"
    assert names[longer].casefold() != names[exact].casefold()


def test_extra_sanitized_alias_does_not_renumber_existing_collision() -> None:
    before = _detail_filenames(["case_one", "case+one"])
    after = _detail_filenames(["case_one", "case+one", "case one"])
    assert before["case_one"] == after["case_one"] == "case_one.csv"
    assert before["case+one"] == after["case+one"]
    assert len({name.casefold() for name in after.values()}) == 3
