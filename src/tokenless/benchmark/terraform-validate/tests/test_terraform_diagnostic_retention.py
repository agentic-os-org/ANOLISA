import importlib.util
import json
import os
import shutil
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
        "small_failure", {}, Path("terraform"), Path("terraform"), Path("tokenless"), tmp_path,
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


def test_rtk_uses_the_supplied_terraform_even_with_another_on_path(
    cli_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "terraform.exe" if os.name == "nt" else "terraform"
    selected = tmp_path / f"native{os.pathsep}terraform" / name
    fallback = tmp_path / "fallback" / name
    for executable in (selected, fallback):
        executable.parent.mkdir()
        executable.touch()
        executable.chmod(0o700)
    if os.name != "nt":
        target = tmp_path / "terraform-1.14.4"
        selected.rename(target)
        selected.symlink_to(target)
    monkeypatch.setenv("PATH", str(fallback.parent))
    assert Path(shutil.which(name)) == fallback
    monkeypatch.setitem(
        sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda name: CharacterCounter())
    )
    monkeypatch.setattr(bench, "CASES", {"valid": {}})
    commands = []

    def run(command, cwd, env, request=None):
        if command[1:] == ["rtk", "config"]:
            config = tmp_path / "config.toml"
            return subprocess.CompletedProcess(command, 0, f"Config: {config}\n", "")
        if command[1] == "--version":
            return subprocess.CompletedProcess(command, 0, "tokenless test", "")
        if os.name == "nt" and command[1] == "rtk":
            assert env["PATHEXT"] == ".exe"
        commands.append(command)
        out = '{"diagnostics":[]}' if command[-1] == "-json" else ""
        if command[1] == "version":
            out = '{"terraform_version":"test"}'
        return subprocess.CompletedProcess(command, 0, out, "")

    monkeypatch.setattr(bench, "run", run)
    monkeypatch.setattr(
        bench, "post_tool", lambda *args: ("", {"disposition": "passthrough"})
    )
    cli_args[1] = str(selected)
    assert bench.main(cli_args) == 0
    command = selected.with_name("terraform")
    assert commands[-1][1:] == ["rtk", str(command), "validate", "-no-color"]
    assert all(cmd[0] == str(selected) for cmd in commands[:-1])


@pytest.mark.skipif(os.name != "posix", reason="requires byte-valued filenames")
def test_lossy_executable_path_stops_before_replay(
    cli_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for dirname in (os.fsdecode(b"native-\xff"), "native-\ufffd"):
        executable = tmp_path / dirname / "terraform"
        executable.parent.mkdir()
        executable.touch(mode=0o700)
    cli_args[1] = str(tmp_path / os.fsdecode(b"native-\xff") / "terraform")
    monkeypatch.setitem(
        sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda name: CharacterCounter())
    )
    monkeypatch.setattr(bench, "run", lambda *args: pytest.fail("unexpected subprocess"))
    with pytest.raises(SystemExit) as error:
        bench.main(cli_args)
    assert error.value.code == 2
    assert "UTF-8" in capsys.readouterr().err
    assert not (tmp_path / "report" / "report.json").exists()


def test_exe_keeps_the_terraform_filter_name(cli_args: list[str], tmp_path: Path) -> None:
    selected = Path(cli_args[1])
    profile = tmp_path / "profile"
    profile.mkdir()
    command = bench.rtk_executable(selected, profile)
    assert command.is_absolute() and command.name == "terraform"
    if os.name == "nt":
        assert command.with_suffix(".exe").samefile(selected)
        command.touch()
        with pytest.raises(ValueError):
            bench.rtk_executable(selected, profile)
    else:
        assert command.samefile(selected)


@pytest.mark.parametrize("sibling", ["terraform.EXE", "TerraForm.Exe"])
def test_windows_rejects_distinct_case_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sibling: str
) -> None:
    selected = tmp_path / "terraform.exe"
    selected.touch()
    other = tmp_path / sibling
    if other.exists():
        pytest.skip("requires a case-sensitive directory")

    # Exercise Windows selection with real, distinct files on Linux CI.
    monkeypatch.setattr(bench, "os", SimpleNamespace(name="nt", fsencode=os.fsencode))
    command = selected.with_name("terraform")
    assert bench.rtk_executable(selected, tmp_path) == command
    other.touch()
    assert not other.samefile(selected)
    with pytest.raises(ValueError, match="ambiguous"):
        bench.rtk_executable(selected, tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="uses a shell fixture")
def test_exe_selects_the_embedded_plan_filter(tmp_path: Path) -> None:
    tokenless = Path(__file__).resolve().parents[3] / "target/debug/tokenless"
    if not tokenless.is_file():
        pytest.skip("build tokenless-cli to run the embedded RTK control")
    selected = tmp_path / "terraform.exe"
    selected.write_text(
        "#!/bin/sh\nprintf 'Refreshing state... [id=test]\\nplan marker\\n'\n",
        encoding="utf-8",
    )
    selected.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if not k.startswith("RTK_")}
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / ".config"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        TOKENLESS_DATA_DIR=str(tmp_path / "data"),
    )
    command = bench.rtk_executable(selected, tmp_path)
    direct = bench.run([str(selected), "plan", "-no-color"], tmp_path, env)
    assert "Refreshing state" in direct.stdout
    result = bench.run(
        [str(tokenless), "rtk", str(command), "plan", "-no-color"], tmp_path, env
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "plan marker"


@pytest.mark.parametrize("filename", ["filters.toml", "config.toml", None])
def test_refuses_custom_or_unknown_rtk_profile(
    cli_args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    filename: str | None,
) -> None:
    monkeypatch.setitem(
        sys.modules, "tiktoken", SimpleNamespace(get_encoding=lambda name: CharacterCounter())
    )
    output = str(tmp_path / "config.toml")
    if filename:
        (tmp_path / filename).touch()
        output = f"Config: {tmp_path / 'config.toml'}\n"

    def run(command, cwd, env, request=None):
        assert command[1:] in (["version", "-json"], ["--version"], ["rtk", "config"])
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(bench, "run", run)
    with pytest.raises(RuntimeError, match="RTK"):
        bench.main(cli_args)
    assert not (tmp_path / "report" / "report.json").exists()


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
            "valid", {}, Path("terraform"), Path("terraform"), Path("tokenless"), tmp_path,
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
            "small_failure", {}, Path("terraform"), Path("terraform"), Path("tokenless"), tmp_path,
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
    monkeypatch.setenv("RTK_TOML_DEBUG", "1")
    monkeypatch.setenv("RTK_NO_TOML", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "custom"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "trusted"))
    profile = tmp_path / "report" / "profile"

    def version(command, cwd, env, request=None):
        assert not any(key.upper().startswith("RTK_") for key in env)
        assert Path(env["HOME"]) == profile
        assert Path(env["XDG_CONFIG_HOME"]) == profile / ".config"
        assert Path(env["XDG_DATA_HOME"]) == profile / ".local" / "share"
        if command[1:] == ["rtk", "config"]:
            config = profile / ".config" / "rtk" / "config.toml"
            return subprocess.CompletedProcess(command, 0, f"Config: {config}\n", "")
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
    assert report["rtk_profile"] == "built-in"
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
