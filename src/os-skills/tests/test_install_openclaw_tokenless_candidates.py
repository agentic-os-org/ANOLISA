# SPDX-License-Identifier: Apache-2.0
"""Exercise OpenClaw adapter selection offline with isolated installation trees."""

import importlib.util
import io
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
INSTALL = Path("openclaw/scripts/install.sh")
OVERRIDE = "ANOLISA_TOKENLESS_ADAPTER_DIR"
spec = importlib.util.spec_from_file_location("openclaw_lookup", SCRIPT)
assert spec is not None and spec.loader is not None
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class AdapterLookupTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.explicit = root / "custom adapter"
        self.system = root / "system"
        self.home = root / "user home/.local/share/anolisa/adapters/tokenless"
        self.source = root / "src/tokenless/adapters/tokenless"
        script = root / "src/os-skills/ai/install-openclaw/scripts" / SCRIPT.name
        script.parent.mkdir(parents=True)
        self.args = Namespace(config=str(root / "selected config.json"), dry_run=False, skip_tokenless=False)
        self.env = {
            "HOME": str(root / "user home"),
            OVERRIDE: str(self.explicit),
            "OPENCLAW_CONFIG_PATH": str(root / "old.json"),
        }

        def local_path(value: str) -> Path:
            if value == "/usr/share/anolisa/adapters/tokenless":
                return self.system
            return Path(value)

        self.enterContext(patch.object(installer.os, "environ", self.env))
        self.enterContext(patch.object(installer, "__file__", str(script)))
        self.enterContext(patch.object(installer, "Path", local_path))
        self.run_command = self.enterContext(patch.object(installer, "run_command"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def make_adapter(self, root: Path, *, complete: bool = True) -> None:
        root.mkdir(parents=True)
        (root / "manifest.json").write_text("{}", encoding="utf-8")
        if complete:
            (root / INSTALL).parent.mkdir(parents=True)
            (root / INSTALL).touch()

    def assert_installs(self, adapter: Path) -> None:
        installer.install_tokenless_plugin(self.args)
        self.run_command.assert_called_once()
        call = self.run_command.call_args
        self.assertEqual(call.args[0], ["bash", str(adapter / INSTALL)])
        self.assertEqual(call.kwargs["dry_run"], self.args.dry_run)
        child = call.kwargs["env"]
        self.assertEqual(child["ANOLISA_ADAPTER_DIR"], str(adapter))
        self.assertEqual(child["ANOLISA_COMPONENT"], "tokenless")
        self.assertEqual(child["ANOLISA_TARGET"], "openclaw")
        self.assertEqual(child["OPENCLAW_CONFIG_PATH"], self.args.config)
        self.assertNotIn("ANOLISA_ADAPTER_DIR", self.env)

    def test_manifest_only_override_does_not_hide_home_installation(self) -> None:
        self.make_adapter(self.explicit, complete=False)
        self.make_adapter(self.home)
        self.assert_installs(self.home)

    def test_first_complete_adapter_wins_in_lookup_order(self) -> None:
        candidates = (self.explicit, self.system, self.home, self.source)
        for candidate in candidates:
            self.make_adapter(candidate)
        for expected in candidates:
            with self.subTest(adapter=expected):
                self.assertEqual(installer.find_tokenless_adapter_dir(), expected)
            (expected / INSTALL).unlink()

    def test_script_directory_and_broken_link_do_not_hide_source(self) -> None:
        self.make_adapter(self.explicit, complete=False)
        (self.explicit / INSTALL).mkdir(parents=True)
        self.make_adapter(self.system, complete=False)
        (self.system / INSTALL).parent.mkdir(parents=True)
        (self.system / INSTALL).symlink_to("missing.sh")
        self.make_adapter(self.source)
        self.assert_installs(self.source)

    def test_missing_or_non_file_manifest_cannot_supply_a_script(self) -> None:
        for root in (self.explicit, self.system):
            self.make_adapter(root)
            (root / "manifest.json").unlink()
        (self.system / "manifest.json").mkdir()
        self.make_adapter(self.home)
        self.assert_installs(self.home)

    def test_script_probe_error_continues_to_next_adapter(self) -> None:
        self.make_adapter(self.explicit)
        self.make_adapter(self.system)
        is_file = Path.is_file

        def probe(path: Path) -> bool:
            if path == self.explicit / INSTALL:
                raise PermissionError("script probe denied")
            return is_file(path)

        with patch.object(Path, "is_file", probe):
            self.assert_installs(self.system)

    def test_no_adapter_prints_install_guidance(self) -> None:
        del self.env[OVERRIDE]
        installer.install_tokenless_plugin(self.args)
        self.run_command.assert_not_called()
        self.assertIn("tokenless adapter not found", self.output.getvalue())
        self.assertIn("make -C src/tokenless openclaw-install", self.output.getvalue())

    def test_only_partial_adapters_report_the_missing_script(self) -> None:
        self.make_adapter(self.explicit, complete=False)
        self.make_adapter(self.home, complete=False)
        installer.install_tokenless_plugin(self.args)
        self.run_command.assert_not_called()
        self.assertIn(str(self.explicit / INSTALL), self.output.getvalue())
        self.assertIn("install script not found", self.output.getvalue())

    def test_script_disappears_between_selection_and_launch(self) -> None:
        self.make_adapter(self.explicit)
        self.make_adapter(self.home)
        selected = installer.find_tokenless_adapter_dir()
        (self.explicit / INSTALL).unlink()
        with patch.object(
            installer, "find_tokenless_adapter_dir", return_value=selected
        ):
            installer.install_tokenless_plugin(self.args)
        self.run_command.assert_not_called()
        self.assertIn(str(self.explicit / INSTALL), self.output.getvalue())

    def test_failed_install_does_not_run_another_adapter(self) -> None:
        self.make_adapter(self.explicit)
        self.make_adapter(self.home)
        self.run_command.side_effect = subprocess.CalledProcessError(1, ["bash"])
        self.assert_installs(self.explicit)
        self.assertIn("tokenless plugin installation failed", self.output.getvalue())
        self.assertIn("You can install it later", self.output.getvalue())

    def test_dry_run_uses_the_complete_adapter(self) -> None:
        self.env[OVERRIDE] = ""
        self.make_adapter(self.system, complete=False)
        self.make_adapter(self.home)
        self.args.dry_run = True
        self.assert_installs(self.home)

    def test_skip_prevents_lookup_and_launch(self) -> None:
        self.args.skip_tokenless = True
        with patch.object(installer, "find_tokenless_adapter_dir") as lookup:
            installer.install_tokenless_plugin(self.args)
        lookup.assert_not_called()
        self.run_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
