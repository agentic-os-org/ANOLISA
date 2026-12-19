#!/usr/bin/env python3
"""Regression tests for plugin-sbom PURL identity (stdlib only)."""

import ast
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

ACTION_DIR = Path(__file__).resolve().parent
SCRIPT = ACTION_DIR / "plugin-sbom.py"

# Captured from the unscoped built-in plugin before the scoped-PURL fix.
GOLDEN_UNSCOPED_JSON = (
    '{"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1, '
    '"metadata": {"component": {"components": [{"type": "library", '
    '"name": "memory-anolisa-openclaw-plugin", "version": "1.0.0", '
    '"bom-ref": "pkg:npm/memory-anolisa-openclaw-plugin@1.0.0", '
    '"purl": "pkg:npm/memory-anolisa-openclaw-plugin@1.0.0", '
    '"hashes": [{"alg": "SHA-256", "content": '
    '"f16d05ec6b29248d2c61adb1e9263f78e4f7bace1b955014a2d17872cfe4064d"}]}]}}, '
    '"components": [{"type": "library", "name": "typebox", "version": "1.1.38", '
    '"bom-ref": "pkg:npm/typebox@1.1.38", "purl": "pkg:npm/typebox@1.1.38"}], '
    '"dependencies": [{"ref": "pkg:npm/memory-anolisa-openclaw-plugin@1.0.0", '
    '"dependsOn": ["pkg:npm/typebox@1.1.38"]}, '
    '{"ref": "pkg:npm/typebox@1.1.38", "dependsOn": []}]}'
)


def load_inventory():
    """Exec the real inventory() from plugin-sbom.py in a minimal namespace."""
    tree = ast.parse(SCRIPT.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "inventory"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"Path": Path, "json": json, "hashlib": hashlib, "quote": quote}
    exec(compile(ast.fix_missing_locations(module), str(SCRIPT), "exec"), namespace)
    return namespace["inventory"]


def write_fixture(root, name, version, dependency, dependency_version):
    """Mirror the package.json / lockfile / esbuild fixture from test.sh."""
    root.mkdir(parents=True)
    (root / "dist").mkdir()
    (root / "package.json").write_text(
        json.dumps({"name": name, "version": version})
    )
    dependency_key = f"node_modules/{dependency}"
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "packages": {
                    dependency_key: {"version": dependency_version},
                    "node_modules/esbuild": {"version": "0.25.0"},
                }
            }
        )
    )
    bundle = b"fixture"
    (root / "dist/index.js").write_bytes(bundle)
    (root / "dist/build-meta.json").write_text(
        json.dumps(
            {
                "outputs": {
                    "dist/index.js": {
                        "bytes": len(bundle),
                        "inputs": {
                            f"{dependency_key}/lib/index.js": {"bytesInOutput": 7},
                            "node_modules/esbuild/bin/esbuild": {"bytesInOutput": 0},
                            "src/index.ts": {"bytesInOutput": 0},
                        },
                    }
                }
            }
        )
    )


INVENTORY = load_inventory()


class PluginSbomTests(unittest.TestCase):
    def test_scoped_plugin_purl_encodes_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "scoped"
            write_fixture(root, "@scope/plugin", "1.0.0", "@scope/dep", "1.2.3")
            document = INVENTORY(root)

        expected_ref = "pkg:npm/%40scope/plugin@1.0.0"
        plugin = document["metadata"]["component"]["components"][0]
        self.assertEqual(plugin["name"], "@scope/plugin")
        self.assertEqual(plugin["bom-ref"], expected_ref)
        self.assertEqual(plugin["purl"], expected_ref)
        self.assertEqual(document["dependencies"][0]["ref"], expected_ref)

        dependency_ref = "pkg:npm/%40scope/dep@1.2.3"
        self.assertEqual(
            document["components"],
            [
                {
                    "type": "library",
                    "name": "@scope/dep",
                    "version": "1.2.3",
                    "bom-ref": dependency_ref,
                    "purl": dependency_ref,
                }
            ],
        )
        self.assertEqual(document["dependencies"][0]["dependsOn"], [dependency_ref])

    def test_unscoped_plugin_json_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "unscoped"
            write_fixture(
                root, "memory-anolisa-openclaw-plugin", "1.0.0", "typebox", "1.1.38"
            )
            actual = json.dumps(INVENTORY(root))

        self.assertEqual(actual, GOLDEN_UNSCOPED_JSON)


if __name__ == "__main__":
    unittest.main()
