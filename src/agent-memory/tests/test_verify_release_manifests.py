"""Check that the release verifier covers every shipped version manifest."""

import importlib.util
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/raw/verify-release.py"
MANIFESTS = (
    "Cargo.toml",
    "Cargo.lock",
    "config/mcp-server.json",
    "adapters/agent-memory/manifest.json",
    "adapters/agent-memory/openclaw/package.json",
    "adapters/agent-memory/openclaw/package-lock.json",
    "adapters/agent-memory/openclaw/openclaw.plugin.json",
)


def load_verify():
    spec = importlib.util.spec_from_file_location("verify_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.verify


class VerifyReleaseManifests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source"
        self.source.mkdir()
        for relative in MANIFESTS:
            target = self.source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, target)
        shutil.copytree(ROOT / "packaging/anolisa", self.source / "packaging/anolisa")
        self.version = tomllib.loads(
            (self.source / "Cargo.toml").read_text(encoding="utf-8")
        )["package"]["version"]
        self.verify = load_verify()

    def rewrite_lock(self, transform) -> None:
        path = self.source / "Cargo.lock"
        lock = tomllib.loads(path.read_text(encoding="utf-8"))
        transform(lock)
        path.write_text(render_toml(lock), encoding="utf-8")

    def test_matching_lockfile_is_accepted(self) -> None:
        self.assertEqual(self.verify(self.source), self.version)

    def test_mismatched_lockfile_version_is_rejected(self) -> None:
        def drift(lock: dict) -> None:
            for package in lock["package"]:
                if package.get("name") == "agent-memory":
                    package["version"] = "0.0.0"

        self.rewrite_lock(drift)
        with self.assertRaisesRegex(ValueError, "Cargo.lock"):
            self.verify(self.source)

    def test_duplicate_agent_memory_package_is_rejected(self) -> None:
        def duplicate(lock: dict) -> None:
            source = next(p for p in lock["package"] if p.get("name") == "agent-memory")
            lock["package"].append(dict(source, version="0.0.0"))

        self.rewrite_lock(duplicate)
        with self.assertRaisesRegex(ValueError, "Cargo.lock"):
            self.verify(self.source)

    def test_missing_agent_memory_package_is_rejected(self) -> None:
        path = self.source / "Cargo.lock"
        lock = tomllib.loads(path.read_text(encoding="utf-8"))
        lock["package"] = [p for p in lock["package"] if p.get("name") != "agent-memory"]
        path.write_text(render_toml(lock), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing agent-memory package"):
            self.verify(self.source)

    def test_non_array_lockfile_package_is_rejected(self) -> None:
        (self.source / "Cargo.lock").write_text("package = 1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "expected an array"):
            self.verify(self.source)

    def test_missing_lockfile_is_rejected(self) -> None:
        (self.source / "Cargo.lock").unlink()
        with self.assertRaisesRegex(ValueError, "Cargo.lock: missing manifest"):
            self.verify(self.source)

    def test_non_table_lockfile_package_is_rejected(self) -> None:
        (self.source / "Cargo.lock").write_text(
            f'version = 4\npackage = [{{ name = "agent-memory", version = "{self.version}" }}, "x"]\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "array of tables"):
            self.verify(self.source)


def render_toml(value: object, path: str = "") -> str:
    if isinstance(value, dict):
        return "".join(render_toml(item, f"{path}.{key}" if path else key) for key, item in value.items())
    if isinstance(value, list):
        if not value:
            return f"{path} = []\n"
        if all(isinstance(item, dict) for item in value):
            tables = []
            for item in value:
                tables.append("[[package]]\n" + render_toml(item))
            return "\n".join(tables)
        return f"{path} = {value!r}\n"
    return f"{path} = {value!r}\n"


if __name__ == "__main__":
    unittest.main()
