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
from pathlib import Path

from swe_runner.trace_extraction.export import _detail_filenames, write_trace_analysis_csvs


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
