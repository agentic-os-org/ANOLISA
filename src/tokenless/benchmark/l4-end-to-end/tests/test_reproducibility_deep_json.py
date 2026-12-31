# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import importlib.util
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets/scripts/analyze_reproducibility.py"
)


def _load_module():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("analyze_reproducibility_deep", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_publication_failed_for_deep_selection_document(tmp_path: Path) -> None:
    module = _load_module()
    (tmp_path / "selection.json").write_text("[" * 20000 + "]" * 20000, encoding="utf-8")

    assert module.publication_failed(str(tmp_path)) is True


def test_read_cell_skips_deep_report_and_result_documents(tmp_path: Path, capsys) -> None:
    module = _load_module()
    repeat = tmp_path / "host1" / "out" / "repeat-1"
    arm = repeat / "arm-a"
    (arm / "run" / "results").mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1 temperature=0\n"
        "[sweep] --- arm a config=test flags=none port=direct\n"
        "[sweep] all arms produced evidence-backed results under out\n",
        encoding="utf-8",
    )
    deep = "[" * 20000 + "]" * 20000
    (arm / "report.json").write_text(deep, encoding="utf-8")
    assert module.read_cell(str(tmp_path), "host1", 1, "a") is None

    (arm / "report.json").write_text('{"instances": {"case": {"prompt_tokens": 1}}}', encoding="utf-8")
    (arm / "run" / "results" / "case.json").write_text(deep, encoding="utf-8")
    assert module.read_cell(str(tmp_path), "host1", 1, "a") == {}
    assert "skipping unreadable result document" in capsys.readouterr().err

    (arm / "run" / "results" / "case.json").write_text('{"success": true}', encoding="utf-8")
    assert module.read_cell(str(tmp_path), "host1", 1, "a") == {}
    assert "without string instance_id" in capsys.readouterr().err
