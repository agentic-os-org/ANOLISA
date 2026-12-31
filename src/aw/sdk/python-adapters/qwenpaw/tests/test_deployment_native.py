"""Exercise the packaged QwenPaw entrypoint with native DTO stand-ins."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import os
from aw_sdk import AwError
from native_fixture import native_modules

with patch.object(sys, "path", [*sys.path, str(Path(__file__).resolve().parents[3] / "python/tests")]):
    from deployment_fixture import descriptor_bytes

MULTI_ADAPTER = json.loads(
    (Path(__file__).resolve().parents[3] / "tests/fixtures/target-availability.json").read_text()
)
BINARY = os.environ["AW_TEST_BINARY"]


class NativeDeployment(unittest.IsolatedAsyncioTestCase):
    async def test_packaged_from_config_uses_descriptor_before_native_registration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aw-plugin-descriptor-") as temporary:
            root = Path(temporary)
            config, descriptor = root / "config.json", root / "descriptor.json"
            document = deepcopy(MULTI_ADAPTER)
            document["spec"]["events"]["session.start"] = {"enabled": True, "steps": []}
            config.write_text(json.dumps(document))
            config.chmod(0o600)
            raw = descriptor_bytes(config, "qwenpaw-installed-native-hooks")
            descriptor.write_bytes(raw)
            descriptor.chmod(0o600)
            with native_modules():
                from aw_sdk.qwenpaw import QwenPawPlugin

                with patch(
                    "aw_sdk.configuration.subprocess.Popen",
                    side_effect=AssertionError("cold-start subprocess"),
                ):
                    plugin = QwenPawPlugin.from_config(
                        str(config),
                        descriptor_file=str(descriptor),
                        executable="/missing/aw",
                        cwd=str(root),
                    )
                self.assertEqual(plugin.instance.capabilities["events"]["session.start"], ["observe"])
                self.assertTrue(plugin.input_enabled)
                self.assertFalse(plugin.registered)
                self.assertEqual(plugin.instance.target, "app")
                self.assertEqual(plugin.instance.availability, "required")
                self.assertEqual(plugin.instance.capabilities["events"]["turn.stop"], ["observe"])
                await plugin.instance.close()
                self.assertEqual(
                    {
                        key: plugin.instance.capabilities[key]
                        for key in ("adapter", "version", "entrypoint")
                    },
                    json.loads(raw)["profile"],
                )
                value = json.loads(raw)
                value["availability"] = "native_fallback"
                descriptor.write_text(json.dumps(value))
                with self.assertRaisesRegex(AwError, "sdk_descriptor_profile_mismatch"):
                    QwenPawPlugin.from_config(str(config), descriptor_file=str(descriptor))
                descriptor.write_bytes(raw)
                document["spec"]["events"] = {}
                config.write_text(json.dumps(document))
                legacy = QwenPawPlugin.from_config(str(config), executable=BINARY, cwd=str(root))
                self.assertEqual(legacy.instance.availability, "required")
                self.assertFalse(legacy.input_enabled)
                self.assertEqual(
                    legacy.instance.capabilities,
                    {
                        **plugin.instance.capabilities,
                        "events": {
                            key: effects
                            for key, effects in plugin.instance.capabilities["events"].items()
                            if key not in ("input.submit", "session.start")
                        },
                    },
                )
                await legacy.instance.close()
                config.write_bytes(config.read_bytes() + b"\n")
                with self.assertRaisesRegex(AwError, "sdk_descriptor_stale"):
                    QwenPawPlugin.from_config(
                        str(config),
                        descriptor_file=str(descriptor),
                        executable="/missing/aw",
                        cwd=str(root),
                    )


if __name__ == "__main__":
    unittest.main()
