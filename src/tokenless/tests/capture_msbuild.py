"""Capture and sanitize the MSBuild console diagnostic fixtures on Windows."""

import argparse
import locale
import os
from pathlib import Path
import re
import subprocess
import tempfile

PROJECT = """<Project DefaultTargets="Build" xmlns="http://schemas.microsoft.com/developer/msbuild/2003">
  <Target Name="Build">
    <Csc Sources="Diagnostics.cs" TargetType="Library" OutputAssembly="Fixture.dll" />
  </Target>
</Project>
"""


def create_project(path: Path, fail: bool) -> None:
    path.mkdir()
    (path / "Fixture.proj").write_text(PROJECT, encoding="ascii")
    lines = [
        "using System;",
        "public static class Fixture {",
        '  [Obsolete("Call the supported replacement for the legacy indexing operation.")]',
        "  private static void Legacy() {}",
        "  public static int Run() {",
        *["    Legacy();"] * 22,
    ]
    if fail:
        lines.extend(f"    int missing_{n} = MissingFixtureValue{n};" for n in range(1, 9))
    lines.extend(["    return 0;", "  }", "}"])
    (path / "Diagnostics.cs").write_text("\n".join(lines) + "\n", encoding="ascii")


def sanitize(text: str, root: Path) -> str:
    text = text.replace(str(root), r"C:\fixtures")
    text = re.sub(
        r"[A-Za-z]:\\Windows\\Microsoft\.NET\\Framework(?:64)?\\[^\\\r\n]+\\Csc\.exe",
        "<compiler>/Csc.exe",
        text,
        flags=re.IGNORECASE,
    )
    return text.replace("\r\n", "\n")


def decode_output(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False))


def capture(executable: Path, destination: Path) -> None:
    env = {**os.environ, "VSLANG": "1033", "DOTNET_CLI_UI_LANGUAGE": "en-US"}
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tokenless-msbuild-") as directory:
        root = Path(directory)
        for name, fail in (("warnings", False), ("failure", True)):
            project = root / f"MSBuild {name} fixture"
            create_project(project, fail)
            for logger, flags in (
                ("normal", ["/v:normal"]),
                ("summary", ["/v:minimal", "/clp:Summary"]),
            ):
                result = subprocess.run(
                    [executable, "/nologo", "/nr:false", *flags, "Fixture.proj"],
                    cwd=project,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
                if result.returncode != int(fail):
                    raise SystemExit(f"{name}/{logger}: unexpected exit {result.returncode}")
                output = destination / f"classic-{name}-{logger}.txt"
                output.write_text(
                    sanitize(decode_output(result.stdout), root),
                    encoding="utf-8",
                    newline="\n",
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--msbuild", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    capture(args.msbuild.resolve(strict=True), args.output)


if __name__ == "__main__":
    main()
