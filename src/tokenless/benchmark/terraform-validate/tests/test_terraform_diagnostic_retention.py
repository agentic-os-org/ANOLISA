import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


SPEC = importlib.util.spec_from_file_location(
    "terraform_validate_bench", Path(__file__).resolve().parents[1] / "bench.py"
)
assert SPEC and SPEC.loader
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)
diagnostic_retention = bench.diagnostic_retention

HEADER = "Error: Unsupported region\n\n"
LOCATION = '  on main.tf line 1, in output "region":\n'
EXCERPT = "   1: value = var.region\n"
DETAIL = "Select a region from the supported list."
DIAGNOSTIC = {
    "severity": "error",
    "summary": "Unsupported region",
    "detail": DETAIL,
    "range": {"filename": "main.tf", "start": {"line": 1}},
}


@pytest.mark.parametrize(
    "excerpt",
    [
        f"   1: value = var.region # {DETAIL}\n",
        f"{EXCERPT}    ├────\n    │ {DETAIL}\n",
    ],
)
def test_diagnostic_detail_must_be_present_outside_source_excerpt(excerpt: str) -> None:
    assert diagnostic_retention(HEADER + LOCATION + excerpt, [DIAGNOSTIC]) == 0


@pytest.mark.parametrize(
    "source_section",
    [
        LOCATION + EXCERPT + "\n",
        LOCATION + EXCERPT,
        LOCATION,
        "  on main.tf line 1:\n  (source code not available)\n\n",
        '  with module.test,\n' + LOCATION + EXCERPT + "\n",
    ],
)
def test_wrapped_explanation_retains_diagnostic(source_section: str) -> None:
    text = HEADER + source_section + "Select a region from\nthe supported list.\n"
    assert diagnostic_retention(text, [DIAGNOSTIC]) == 1


def test_diagnostic_without_source_range() -> None:
    no_range = {**DIAGNOSTIC, "range": None}
    assert diagnostic_retention(HEADER + DETAIL, [no_range]) == 1


def test_repeated_diagnostics_count_by_occurrence() -> None:
    text = HEADER + LOCATION + EXCERPT + "\n" + DETAIL + "\n\n"
    expected = [DIAGNOSTIC, DIAGNOSTIC]
    assert diagnostic_retention(text, expected) == 1
    assert diagnostic_retention((text * 2).replace("\n", "\r\n"), expected) == 2


class CharacterCounter:
    name = "test-character-counter"

    def encode_ordinary(self, text: str) -> str:
        return text


@pytest.mark.parametrize("recovery", ["shell", "none"])
@pytest.mark.parametrize("rtk_exit", [1, 0])
def test_post_tool_receives_the_matching_text_and_command_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: str, rtk_exit: int
) -> None:
    native = HEADER + LOCATION + EXCERPT + "\n" + DETAIL + "\n"
    rtk = native + "\n"
    requests = []

    def run(command, cwd, env, request=None):
        if command[1] == "init":
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[-1] == "-json":
            return subprocess.CompletedProcess(
                command, 1, json.dumps({"diagnostics": [DIAGNOSTIC]}), ""
            )
        if command[1] == "validate":
            return subprocess.CompletedProcess(command, 1, "", native)
        if command[1] == "rtk":
            return subprocess.CompletedProcess(command, rtk_exit, "", rtk)

        assert command[1] == "compress"
        supplied = request["input"]
        requests.append(supplied)
        routed = supplied["output_optimization"] == "rtk"
        result = {
            "output": rtk.replace("\n", "\r\n") if routed else "diagnostic missing\r\n",
            "disposition": (
                ("tool_error" if rtk_exit else "passthrough") if routed else "applied"
            ),
            "recoverability": "lossless" if routed else "retrievable",
            "applied_operations": [],
            "before_tokens": 80,
            "after_tokens": 80 if routed else 3,
            "tokenizer_id": "test",
        }
        return subprocess.CompletedProcess(command, 0, json.dumps({"result": result}), "")

    monkeypatch.setattr(bench, "run", run)
    result = bench.evaluate_case(
        "small_failure", {}, Path("terraform"), Path("tokenless"), tmp_path,
        {}, CharacterCounter(), recovery,
    )
    assert [
        (item["content"], item["exit_code"], item["output_optimization"])
        for item in requests
    ] == [
        (rtk, rtk_exit, "rtk"),
        (native, 1, "none"),
    ]
    assert [item["status"] for item in requests] == [
        "error" if rtk_exit else "success",
        "error",
    ]
    assert all(item["capabilities"]["recovery"] == {"kind": recovery} for item in requests)

    outputs = result["outputs"]
    assert outputs["native"]["exit_code"] == 1
    assert outputs["rtk"]["comparable"] == (rtk_exit == 1)
    assert outputs["post_tool_rtk"]["comparable"] == (rtk_exit == 1)
    assert outputs["post_tool_rtk"]["passed_through_rtk"] is True
    assert outputs["post_tool_rtk"]["disposition"] == (
        "tool_error" if rtk_exit else "passthrough"
    )
    assert outputs["post_tool_rtk"]["tokens"] == len(rtk)
    assert outputs["post_tool_native"]["recoverability"] == "retrievable"
    assert outputs["post_tool_native"]["comparable"] is False
    assert "exit_code" not in outputs["post_tool_native"]
    assert (tmp_path / "small_failure" / "post_tool_rtk.txt").read_bytes() == (
        rtk.encode("utf-8")
    )


def test_wrong_structured_exit_is_reported_before_json_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(command, cwd, env, request=None):
        if command[-1] == "-json":
            return subprocess.CompletedProcess(command, 2, "", "terraform failed")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(bench, "run", run)
    with pytest.raises(RuntimeError, match="text=0, json=2; terraform failed"):
        bench.evaluate_case(
            "valid", {}, Path("terraform"), Path("tokenless"), tmp_path,
            {}, CharacterCounter(), "shell",
        )


@pytest.mark.parametrize(
    ("diagnostic", "message"),
    [
        (DIAGNOSTIC, "Native text could not be verified"),
        (DIAGNOSTIC | {"severity": "warning"}, "warning consolidation is unsupported"),
    ],
)
def test_unverifiable_native_output_stops_before_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, diagnostic: dict, message: str
) -> None:
    def run(command, cwd, env, request=None):
        if command[1] == "init":
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[-1] == "-json":
            return subprocess.CompletedProcess(
                command, 1, json.dumps({"diagnostics": [diagnostic]}), ""
            )
        assert command[1] == "validate"
        return subprocess.CompletedProcess(command, 1, "", "unrelated failure")

    monkeypatch.setattr(bench, "run", run)
    with pytest.raises(RuntimeError, match=message):
        bench.evaluate_case(
            "small_failure", {}, Path("terraform"), Path("tokenless"), tmp_path,
            {}, CharacterCounter(), "shell",
        )


@pytest.fixture
def cli_args(tmp_path: Path) -> list[str]:
    terraform = tmp_path / "terraform.exe"
    tokenless = tmp_path / "tokenless.exe"
    for stub in (terraform, tokenless):
        stub.touch()
        stub.chmod(0o700)
    return ["--terraform", str(terraform), "--tokenless", str(tokenless),
            "--report-dir", str(tmp_path / "report")]


def test_nonempty_report_dir_rejected_before_writing(
    cli_args: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    sentinel = report_dir / "previous-run.txt"
    sentinel.write_text("keep this run", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        bench.main(cli_args)
    assert error.value.code == 2
    assert "new or empty directory" in capsys.readouterr().err
    assert list(report_dir.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "keep this run"


@pytest.mark.parametrize(("flags", "exit_code"), [([], 0), (["--fail-on-incomparable"], 1)])
def test_incomparable_run_writes_summary_even_when_used_as_a_gate(
    cli_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    flags: list[str], exit_code: int,
) -> None:
    monkeypatch.setitem(
        sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda name: CharacterCounter())
    )

    def version(command, cwd, env, request=None):
        text = (
            '{"terraform_version":"test"}'
            if command[1] == "version"
            else "tokenless test"
        )
        return subprocess.CompletedProcess(command, 0, text, "")

    def evaluate_case(name, *args):
        assert args[-1] == "shell"
        return {
            "case": name,
            "outputs": {"rtk": {"comparable": name != "small_failure"}},
        }

    monkeypatch.setattr(bench, "run", version)
    monkeypatch.setattr(bench, "evaluate_case", evaluate_case)
    (tmp_path / "report").mkdir()
    assert bench.main(cli_args + flags) == exit_code
    report = json.loads((tmp_path / "report" / "report.json").read_text(encoding="utf-8"))
    assert report["post_tool_recovery"] == "shell"
    assert report["post_tool_routes"] == {
        "post_tool_native": {
            "cloud_net_modes": ["pretool_rtk", "posttool_native"],
            "output_optimization": "none",
            "prospective": False,
        },
        "post_tool_rtk": {
            "cloud_net_modes": [],
            "output_optimization": "rtk",
            "prospective": True,
        },
    }
    assert report["summary"] == {
        "comparable": False, "incomparable": [{"case": "small_failure", "path": "rtk"}]
    }
