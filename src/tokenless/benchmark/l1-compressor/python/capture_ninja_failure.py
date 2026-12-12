#!/usr/bin/env python3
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

"""Write a reproducible, real Ninja compiler failure to stdout."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> None:
    ninja = shutil.which("ninja")
    if ninja is None:
        raise SystemExit("Required capture tool not found on PATH: ninja")
    if shutil.which("gcc") is None:
        raise SystemExit("Required capture tool not found on PATH: gcc")

    with TemporaryDirectory(prefix="tokenless-ninja-") as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        object_dir = "CMakeFiles/diagnostic_demo.dir/src"
        (root / object_dir).mkdir(parents=True)
        rules = [
            "rule compile",
            "  command = gcc -fdiagnostics-color=never -c $in -o $out",
            "  description = Building C object $out",
        ]
        objects = []
        for i in range(1, 25):
            stem = f"diagnostic_helper_{i:02d}"
            (root / f"src/{stem}.c").write_text(
                f"int helper_{i}(void) {{ return {i}; }}\n", encoding="ascii"
            )
            obj = f"{object_dir}/{stem}.c.o"
            objects.append(obj)
            rules.append(f"build {obj}: compile src/{stem}.c")

        failing_object = f"{object_dir}/diagnostic_main.c.o"
        (root / "src/diagnostic_main.c").write_text(
            "int main(void) {\n    return missing_value;\n}\n", encoding="ascii"
        )
        prerequisites = " ".join(objects)
        rules.append(
            f"build {failing_object}: compile src/diagnostic_main.c | {prerequisites}"
        )
        rules.append(f"default {failing_object}")
        (root / "build.ninja").write_text("\n".join(rules) + "\n", encoding="ascii")

        # Use the executable found on PATH with fixed arguments and no shell.
        result = subprocess.run(  # noqa: S603
            [os.path.abspath(ninja), "-j1"],
            cwd=root,
            env={**os.environ, "LC_ALL": "C", "NINJA_STATUS": "[%f/%t] "},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if result.returncode != 1 or b"missing_value" not in result.stdout:
            sys.stderr.buffer.write(result.stdout)
            raise SystemExit(
                f"Expected Ninja to fail with exit 1, got {result.returncode}"
            )
        sys.stdout.buffer.write(result.stdout)


if __name__ == "__main__":
    main()
