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

"""Unit tests verifying Hermes clone_repo() creates missing parent directories."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALL_SCRIPT = (
    Path(__file__).resolve().parents[1] / "ai" / "install-hermes" / "scripts" / "install.sh"
)


@unittest.skipIf(os.name == "nt", "Requires bash")
class HermesCloneParentDirTests(unittest.TestCase):
    def test_clone_repo_creates_missing_parent_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            git_stub = fake_bin / "git"
            git_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [ \"$1\" = \"clone\" ]; then\n"
                "  dest=\"${@: -1}\"\n"
                "  parent=\"$(dirname -- \"$dest\")\"\n"
                "  [ -d \"$parent\" ] || { echo \"missing parent: $parent\" >&2; exit 1; }\n"
                "  mkdir -p \"$dest/.git\"\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            git_stub.chmod(0o755)
            install_dir = Path(tmp) / "nested" / "deep" / "hermes-agent"
            harness = (
                "log_info() { :; }; log_success() { :; }; log_error() { echo \"$*\" >&2; }; log_warn() { :; }\n"
                f"source <(tr -d '\\r' < '{INSTALL_SCRIPT}' | sed -n '/^clone_repo()/,/^}}/p')\n"
                f"INSTALL_DIR='{install_dir}'\n"
                f"BRANCH='main'\n"
                f"REPO_URL_SSH='ssh://example.invalid/repo.git'\n"
                f"REPO_URL_HTTPS='https://example.invalid/repo.git'\n"
                f"PATH='{fake_bin}':\"$PATH\"\n"
                "clone_repo\n"
            )
            res = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", harness],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
            self.assertTrue((install_dir / ".git").is_dir())


if __name__ == "__main__":
    unittest.main()
