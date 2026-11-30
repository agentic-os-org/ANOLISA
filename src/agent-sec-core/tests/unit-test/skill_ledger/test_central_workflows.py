"""Central-store behavior of the retrofitted ledger commands."""

import base64
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from agent_sec_cli.skill_ledger.core.auditor import audit
from agent_sec_cli.skill_ledger.core.certifier import scan_batch, scan_skill
from agent_sec_cli.skill_ledger.core.checker import check, manifest_only_status
from agent_sec_cli.skill_ledger.core.decision import (
    decide_skill,
    export_skill,
    show_skill,
)
from agent_sec_cli.skill_ledger.core.resolver import resolve_activation
from agent_sec_cli.skill_ledger.errors import SignatureInvalidError
from agent_sec_cli.skill_ledger.models.manifest import (
    SignedManifest,
)
from agent_sec_cli.skill_ledger.signing.base import SigningBackend
from agent_sec_cli.skill_ledger.store import CentralStore, derive_skill_id


class InMemoryEd25519Backend(SigningBackend):
    """Test-only backend holding an Ed25519 key in memory."""

    def __init__(self) -> None:
        self._private_key = Ed25519PrivateKey.generate()
        raw_pub = self._private_key.public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw
        )
        self._fingerprint = f"sha256:{hashlib.sha256(raw_pub).hexdigest()}"

    @property
    def name(self) -> str:
        return "ed25519"

    def generate_keys(self, passphrase=None):
        return {"fingerprint": self._fingerprint}

    def sign(self, data: bytes) -> tuple[str, str]:
        raw_sig = self._private_key.sign(data)
        return base64.b64encode(raw_sig).decode("ascii"), self._fingerprint

    def verify(self, data: bytes, signature_b64: str, fingerprint: str) -> bool:
        if fingerprint != self._fingerprint:
            raise SignatureInvalidError("unknown fingerprint")
        try:
            self._private_key.public_key().verify(base64.b64decode(signature_b64), data)
            return True
        except InvalidSignature:
            raise SignatureInvalidError("signature verification failed")

    def get_public_key_fingerprint(self) -> str:
        return self._fingerprint


class CentralWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp())
        self.data_home = self.tmpdir / "data"
        self.config_home = self.tmpdir / "config"
        self.skills_dir = self.tmpdir / "skills"
        self.skills_dir.mkdir(parents=True)
        self._env_previous = {
            key: os.environ.get(key)
            for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "HOME")
        }
        os.environ["XDG_DATA_HOME"] = str(self.data_home)
        os.environ["XDG_CONFIG_HOME"] = str(self.config_home)
        config_dir = self.config_home / "agent-sec" / "skill-ledger"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text(
            json.dumps(
                {
                    "ledgerStore": "central",
                    "managedSkillDirs": [str(self.skills_dir)],
                }
            ),
            encoding="utf-8",
        )
        self.backend = InMemoryEd25519Backend()
        self.skill_dir = self.skills_dir / "demo-skill"
        self.skill_dir.mkdir()
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\n---\n# Demo\n", encoding="utf-8"
        )
        self.store = CentralStore(
            self.data_home / "agent-sec" / "skill-ledger" / "store"
        )
        self.generation_dir = (
            self.store.root
            / "skills"
            / derive_skill_id(self.skill_dir)
            / "generations"
            / "g000001"
        )

    def tearDown(self) -> None:
        for key, value in self._env_previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_scan_writes_only_central_generation(self) -> None:
        result = scan_skill(str(self.skill_dir), self.backend)
        self.assertEqual(result["versionId"], "v000001")
        self.assertIn(result["scanStatus"], {"pass", "warn"})

        self.assertTrue((self.generation_dir / "latest.json").is_file())
        self.assertTrue((self.generation_dir / "versions" / "v000001.json").is_file())
        self.assertTrue(
            (self.generation_dir / "snapshots" / "v000001" / "SKILL.md").is_file()
        )
        self.assertFalse((self.skill_dir / ".skill-meta").exists())

        manifest = SignedManifest.from_file(
            str(self.generation_dir / "versions" / "v000001.json")
        )
        self.assertEqual(manifest.schemaVersion, 2)
        self.assertIsNotNone(manifest.identity)
        self.assertEqual(manifest.identity.canonicalSkillDir, str(self.skill_dir))

    def test_scan_batch_registers_baseline(self) -> None:
        results = scan_batch([self.skill_dir], self.backend)
        self.assertEqual(results[0]["status"], "scanned")
        self.assertTrue((self.generation_dir / "latest.json").is_file())

    def test_check_and_drift_read_central_generation(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)
        checked = check(str(self.skill_dir), self.backend)
        self.assertIn(checked["status"], {"pass", "warn"})
        self.assertEqual(checked["versionId"], "v000001")

        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\n---\n# Demo changed\n"
        )
        drifted = manifest_only_status(str(self.skill_dir), self.backend)
        self.assertIn(drifted["status"], {"pass", "warn"})
        self.assertEqual(check(str(self.skill_dir), self.backend)["status"], "drifted")

    def test_unregistered_skill_reads_none_then_scan_registers(self) -> None:
        self.assertEqual(check(str(self.skill_dir), self.backend)["status"], "none")
        scan_skill(str(self.skill_dir), self.backend)
        self.assertIn(
            check(str(self.skill_dir), self.backend)["status"], {"pass", "warn"}
        )

    def test_decide_writes_v2_activation_contract(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)

        decided = decide_skill(str(self.skill_dir), self.backend, action="allow")
        self.assertEqual(decided["status"], "decided")

        activation_path = self.generation_dir / "activation.json"
        contract = json.loads(activation_path.read_text(encoding="utf-8"))
        self.assertEqual(contract["schemaVersion"], 2)
        self.assertEqual(contract["skillId"], derive_skill_id(self.skill_dir))
        self.assertEqual(contract["generationId"], "g000001")
        self.assertEqual(
            contract["target"], {"kind": "snapshot", "versionId": "v000001"}
        )
        self.assertFalse((self.skill_dir / ".skill-meta").exists())

    def test_block_decision_hides_skill(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)
        decide_skill(str(self.skill_dir), self.backend, action="block")

        activation = resolve_activation(
            str(self.skill_dir), self.backend, write_activation=False
        )
        self.assertEqual(activation["schemaVersion"], 2)
        self.assertIsNone(activation["activeVersionId"])

        contract = json.loads(
            (self.generation_dir / "activation.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(contract["target"])

    def test_audit_verifies_central_chain(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)
        result = audit(str(self.skill_dir), self.backend, verify_snapshots=True)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["versions_checked"], 1)

    def test_show_and_export_use_central_artifacts(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)
        shown = show_skill(str(self.skill_dir), self.backend)
        self.assertIn(shown["latestStatus"], {"pass", "warn"})
        self.assertEqual(shown["latestVersionId"], "v000001")

        out_dir = self.tmpdir / "exported"
        exported = export_skill(
            str(self.skill_dir),
            self.backend,
            version="latest",
            output=str(out_dir),
        )
        self.assertEqual(exported["versionId"], "v000001")
        self.assertTrue((out_dir / "snapshot" / "SKILL.md").is_file())

    def test_hermes_nested_skill_uses_live_dir_and_v2_contract(self) -> None:
        nested = self.skills_dir / "mlops" / "axolotl"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text(
            "---\nname: axolotl\n---\n# Axolotl\n", encoding="utf-8"
        )

        scan_skill(str(nested), self.backend)
        decide_skill(str(nested), self.backend, action="allow")

        shown = show_skill(str(nested), self.backend)
        self.assertIn(shown["latestStatus"], {"pass", "warn"})
        self.assertEqual(shown["latestVersionId"], "v000001")
        self.assertEqual(shown["canonicalSkillDir"], str(nested))
        self.assertFalse((nested / ".skill-meta").exists())

        skill_store = self.store.root / "skills" / derive_skill_id(nested)
        contract = json.loads(
            (skill_store / "generations" / "g000001" / "activation.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(contract["schemaVersion"], 2)
        self.assertEqual(contract["skillId"], derive_skill_id(nested))
        self.assertEqual(
            contract["target"], {"kind": "snapshot", "versionId": "v000001"}
        )
        snapshot = skill_store / "generations" / "g000001" / "snapshots" / "v000001"
        self.assertTrue((snapshot / "SKILL.md").is_file())

    def test_store_copy_outside_managed_dirs_is_unmanaged(self) -> None:
        stray = self.tmpdir / "store-copy" / "snapshots" / "v000001"
        stray.mkdir(parents=True)
        (stray / "SKILL.md").write_text(
            "---\nname: stray\n---\n# Stray\n", encoding="utf-8"
        )

        shown = show_skill(str(stray), self.backend)
        self.assertFalse(shown["managed"])
        self.assertEqual(shown["latestStatus"], "unmanaged")
        self.assertEqual(shown["reasonCode"], "unmanaged_skill_root")

    def test_identity_mismatch_is_rejected(self) -> None:
        scan_skill(str(self.skill_dir), self.backend)
        latest = self.generation_dir / "latest.json"
        data = json.loads(latest.read_text(encoding="utf-8"))
        data["identity"]["generationId"] = "g000099"
        latest.write_text(json.dumps(data), encoding="utf-8")

        checked = check(str(self.skill_dir), self.backend)
        self.assertEqual(checked["status"], "tampered")


class EmbeddedDefaultsUnchangedTests(unittest.TestCase):
    def test_embedded_layout_used_when_config_absent(self) -> None:
        tmpdir = Path(tempfile.mkdtemp())
        previous = {
            key: os.environ.get(key) for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME")
        }
        os.environ["XDG_DATA_HOME"] = str(tmpdir / "data")
        os.environ["XDG_CONFIG_HOME"] = str(tmpdir / "config")
        try:
            skill = tmpdir / "skills" / "embedded-skill"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("---\nname: embedded-skill\n---\n")
            backend = InMemoryEd25519Backend()
            scan_skill(str(skill), backend)
            self.assertTrue((skill / ".skill-meta" / "latest.json").is_file())
            manifest = SignedManifest.from_file(
                str(skill / ".skill-meta" / "latest.json")
            )
            self.assertEqual(manifest.schemaVersion, 1)
            self.assertIsNone(manifest.identity)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
