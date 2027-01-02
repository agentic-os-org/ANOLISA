# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import builtins
import json
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/analyze_runs.py"


def _load_analyze():
    with pytest.MonkeyPatch.context() as paths:
        paths.syspath_prepend(str(SCRIPT.parent))
        return runpy.run_path(str(SCRIPT))


@pytest.mark.parametrize("with_audit", [False, True])
def test_prompt_guidance_reads_utf8_metadata_under_cp936(
    tmp_path: Path, with_audit: bool
) -> None:
    analyze = _load_analyze()
    host = tmp_path / "host1"
    host.mkdir()
    (host / "prompts.provenance").write_text(
        "corpus_rev=abc123\ncorpus_branch=bench/\u6d4b\ncorpus_files=3\n",
        encoding="utf-8",
    )
    if with_audit:
        (host / "prompt_disclosure_audit.json").write_text(
            json.dumps(
                {
                    "summary": {"method": "\u6d4b\u8bd5"},
                    "instances": [{"instance_id": "case", "note": "\u6570\u636e"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    original_open = builtins.open

    def cp936_open(file, *args, **kwargs):
        mode = kwargs.get("mode", args[0] if args else "r")
        if "b" not in mode and "encoding" not in kwargs:
            kwargs = {**kwargs, "encoding": "cp936"}
        return original_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=cp936_open):
        guidance = analyze["prompt_guidance"](str(tmp_path), {"host1": "host1"})

    disclosure = guidance["fix_disclosure"]
    if with_audit:
        assert disclosure["audited"] is True
        assert disclosure["method"] == "\u6d4b\u8bd5"
        assert disclosure["audited_prompts_by_host"] == {"host1": 1}
        assert disclosure["corpus_files_by_host"] == {"host1": 3}
    else:
        assert disclosure["audited"] is False
