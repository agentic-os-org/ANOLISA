"""Tests for the external central ledger store and embedded->central migration."""

import base64
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_sec_cli.skill_ledger.config import (
    LEDGER_STORE_CENTRAL,
    LEDGER_STORE_EMBEDDED,
    ConfigError,
    resolve_ledger_store,
    validate_ledger_store,
)
from agent_sec_cli.skill_ledger.core.file_hasher import compute_file_hashes
from agent_sec_cli.skill_ledger.core.manifest_integrity import (
    CENTRAL_SCHEMA_REQUIRED_ERROR,
    verify_manifest_authenticity,
)
from agent_sec_cli.skill_ledger.core.version_chain import (
    create_snapshot,
    save_manifest,
    snapshot_dir_path,
)
from agent_sec_cli.skill_ledger.errors import SignatureInvalidError
from agent_sec_cli.skill_ledger.models.manifest import (
    ManifestIdentity,
    ManifestSignature,
    SignedManifest,
)
from agent_sec_cli.skill_ledger.signing.base import SigningBackend
from agent_sec_cli.skill_ledger.store import (
    ACTIVATION_SCHEMA_VERSION,
    CentralStore,
    CentralStoreError,
    central_activation_contract,
    ledger_layout,
    migrate_skill_to_central,
    verify_central_skill,
)
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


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


def _sign(manifest: SignedManifest, backend: SigningBackend) -> SignedManifest:
    manifest.manifestHash = manifest.compute_manifest_hash()
    value, fingerprint = backend.sign(manifest.manifestHash.encode("utf-8"))
    manifest.signature = ManifestSignature(
        algorithm=backend.name, value=value, keyFingerprint=fingerprint
    )
    return manifest


class StoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp())
        self.skill_dir = self.tmpdir / "demo-skill"
        self.skill_dir.mkdir()
        (self.skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\n---\n# Demo\n", encoding="utf-8"
        )
        (self.skill_dir / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        self.backend = InMemoryEd25519Backend()
        self.store = CentralStore(self.tmpdir / "store")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_embedded(self, *, scan_status: str = "pass", versions: int = 1) -> None:
        previous_id = None
        previous_sig = None
        for index in range(versions):
            version_id = f"v{index + 1:06d}"
            manifest = SignedManifest(
                versionId=version_id,
                previousVersionId=previous_id,
                previousManifestSignature=previous_sig,
                skillName=self.skill_dir.name,
                fileHashes=compute_file_hashes(str(self.skill_dir)),
                scanStatus=scan_status,
            )
            _sign(manifest, self.backend)
            save_manifest(str(self.skill_dir), manifest)
            create_snapshot(str(self.skill_dir), version_id)
            previous_id = version_id
            previous_sig = manifest.signature.value
            # Mutate content so the next version differs.
            (self.skill_dir / "run.sh").write_text(
                f"#!/bin/sh\necho v{index}\n", encoding="utf-8"
            )


class ConfigTests(unittest.TestCase):
    def test_default_is_embedded(self) -> None:
        self.assertEqual(resolve_ledger_store({}), LEDGER_STORE_EMBEDDED)

    def test_central_accepted(self) -> None:
        self.assertEqual(
            resolve_ledger_store({"ledgerStore": "central"}), LEDGER_STORE_CENTRAL
        )

    def test_invalid_rejected(self) -> None:
        with self.assertRaises(ConfigError):
            validate_ledger_store("remote")


class LayoutTests(StoreTestCase):
    def test_embedded_layout_paths(self) -> None:
        layout = ledger_layout(self.skill_dir, mode=LEDGER_STORE_EMBEDDED)
        self.assertFalse(layout.is_central)
        self.assertEqual(
            layout.snapshot_dir("v000001"),
            snapshot_dir_path(str(self.skill_dir), "v000001"),
        )
        self.assertEqual(layout.load_latest(), None)

    def test_unregistered_central_is_inert(self) -> None:
        layout = self.store.layout(self.skill_dir, create=False)
        self.assertTrue(layout.is_central)
        self.assertFalse(layout.registered)
        self.assertIsNone(layout.load_latest())
        self.assertEqual(layout.list_version_artifact_ids(), [])
        with self.assertRaises(CentralStoreError):
            layout.save_manifest(SignedManifest(skillName="x"))


class IdentityTests(StoreTestCase):
    def test_opaque_id_and_generation_rotation(self) -> None:
        identity = self.store.plan_identity(self.skill_dir, create=True)
        assert identity is not None
        self.assertNotEqual(identity.skill_id, self.skill_dir.name)
        self.assertEqual(identity.generation_id, "g000001")
        self.store.commit_identity(identity)

        # Same directory, same inode -> same generation.
        same = self.store.plan_identity(self.skill_dir, create=True)
        assert same is not None
        self.assertEqual(same.generation_id, "g000001")

        # Replace the directory (new inode) -> new generation. Rename the old
        # directory aside so its inode stays allocated; filesystems such as
        # ext4 recycle freed inode numbers, which would otherwise keep the
        # installation marker unchanged and the test flaky.
        self.skill_dir.rename(self.skill_dir.with_name("demo-skill-retired"))
        self.skill_dir.mkdir()
        replaced = self.store.plan_identity(self.skill_dir, create=False)
        self.assertIsNone(replaced)
        rotated = self.store.plan_identity(self.skill_dir, create=True)
        assert rotated is not None
        self.assertEqual(rotated.skill_id, identity.skill_id)
        self.assertEqual(rotated.generation_id, "g000002")

    def test_registry_roundtrip_and_corruption(self) -> None:
        identity = self.store.resolve_identity(self.skill_dir, create=True)
        assert identity is not None
        identities = self.store.list_identities()
        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0].skill_id, identity.skill_id)
        self.store.registry_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(CentralStoreError):
            self.store.load_registry()


class ManifestV2Tests(StoreTestCase):
    def test_v1_json_has_no_v2_fields(self) -> None:
        manifest = SignedManifest(skillName="demo-skill")
        data = json.loads(manifest.to_json())
        self.assertNotIn("schemaVersion", data)
        self.assertNotIn("identity", data)

    def test_v2_requires_identity(self) -> None:
        identity = ManifestIdentity(
            skillId="a" * 32,
            canonicalSkillDir=str(self.skill_dir),
            generationId="g000001",
        )
        manifest = SignedManifest(
            skillName="demo-skill",
            schemaVersion=2,
            identity=identity,
        )
        _sign(manifest, self.backend)
        valid, error = verify_manifest_authenticity(
            manifest,
            self.backend,
            expected_skill_name="demo-skill",
            expected_identity=identity,
        )
        self.assertTrue(valid, error)

        valid, error = verify_manifest_authenticity(
            manifest,
            self.backend,
            expected_skill_name="demo-skill",
            expected_identity=None,
        )
        self.assertFalse(valid)

    def test_v1_rejected_for_central_identity(self) -> None:
        identity = ManifestIdentity(
            skillId="a" * 32,
            canonicalSkillDir=str(self.skill_dir),
            generationId="g000001",
        )
        manifest = SignedManifest(skillName="demo-skill")
        _sign(manifest, self.backend)
        valid, error = verify_manifest_authenticity(
            manifest,
            self.backend,
            expected_skill_name="demo-skill",
            expected_identity=identity,
        )
        self.assertFalse(valid)
        self.assertEqual(error, CENTRAL_SCHEMA_REQUIRED_ERROR)


class MigrationTests(StoreTestCase):
    def test_migrates_and_verifies(self) -> None:
        self._write_embedded(scan_status="pass", versions=2)
        report = migrate_skill_to_central(
            self.skill_dir, self.backend, store=self.store
        )
        self.assertFalse(report["alreadyMigrated"])
        self.assertEqual(report["versionsImported"], 2)
        self.assertTrue(report["removedEmbedded"])
        self.assertFalse((self.skill_dir / ".skill-meta").exists())

        identity = self.store.plan_identity(self.skill_dir, create=False)
        assert identity is not None
        gen = self.store.generation_dir(identity)
        self.assertTrue((gen / "latest.json").is_file())
        self.assertTrue((gen / "versions" / "v000001.json").is_file())
        self.assertTrue((gen / "versions" / "v000002.json").is_file())
        self.assertTrue((gen / "snapshots" / "v000001").is_dir())
        self.assertTrue((gen / "activation.json").is_file())

        latest = json.loads((gen / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schemaVersion"], 2)
        self.assertEqual(latest["identity"]["skillId"], identity.skill_id)
        self.assertEqual(latest["identity"]["generationId"], "g000001")

        activation = json.loads((gen / "activation.json").read_text(encoding="utf-8"))
        self.assertEqual(activation["schemaVersion"], ACTIVATION_SCHEMA_VERSION)
        self.assertEqual(activation["target"]["versionId"], "v000002")

        verified = verify_central_skill(self.skill_dir, self.backend, store=self.store)
        self.assertTrue(verified["valid"], verified["errors"])
        self.assertEqual(verified["versionsChecked"], 2)

    def test_rerun_is_idempotent(self) -> None:
        self._write_embedded(scan_status="pass")
        migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)
        again = migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)
        self.assertTrue(again["alreadyMigrated"])

    def test_keep_embedded(self) -> None:
        self._write_embedded(scan_status="pass")
        report = migrate_skill_to_central(
            self.skill_dir,
            self.backend,
            store=self.store,
            remove_embedded=False,
        )
        self.assertFalse(report["removedEmbedded"])
        self.assertTrue((self.skill_dir / ".skill-meta").is_dir())
        verified = verify_central_skill(self.skill_dir, self.backend, store=self.store)
        self.assertTrue(verified["valid"])

    def test_refuses_invalid_source_and_keeps_embedded(self) -> None:
        self._write_embedded(scan_status="pass")
        snapshot = snapshot_dir_path(str(self.skill_dir), "v000001")
        (snapshot / "run.sh").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(CentralStoreError):
            migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)
        self.assertTrue((self.skill_dir / ".skill-meta").is_dir())
        self.assertEqual(self.store.list_identities(), [])

    def test_unregistered_orphan_generation_is_replaced(self) -> None:
        self._write_embedded(scan_status="pass")
        plan = self.store.plan_identity(self.skill_dir, create=True)
        assert plan is not None
        orphan = self.store.generation_dir(plan)
        orphan.mkdir(parents=True)
        (orphan / "stale.txt").write_text("stale", encoding="utf-8")
        report = migrate_skill_to_central(
            self.skill_dir, self.backend, store=self.store
        )
        self.assertEqual(report["versionsImported"], 1)
        self.assertFalse((orphan / "stale.txt").exists())

    def test_interruption_before_publish_resumes(self) -> None:
        self._write_embedded(scan_status="pass", versions=2)
        real_replace = os.replace

        def fail_publish(src, dst):
            if Path(dst).name == "g000001":
                raise OSError("simulated crash before atomic publish")
            return real_replace(src, dst)

        with patch(
            "agent_sec_cli.skill_ledger.store.os.replace", side_effect=fail_publish
        ):
            with self.assertRaises(OSError):
                migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)

        self.assertTrue((self.skill_dir / ".skill-meta").is_dir())
        self.assertEqual(self.store.list_identities(), [])
        if self.store.staging_dir.exists():
            self.assertEqual(list(self.store.staging_dir.iterdir()), [])

        report = migrate_skill_to_central(
            self.skill_dir, self.backend, store=self.store
        )
        self.assertFalse(report["alreadyMigrated"])
        self.assertEqual(report["versionsImported"], 2)
        identity = self.store.plan_identity(self.skill_dir, create=False)
        assert identity is not None
        contract = json.loads(
            (self.store.generation_dir(identity) / "activation.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(contract["target"]["versionId"], "v000002")
        verified = verify_central_skill(self.skill_dir, self.backend, store=self.store)
        self.assertTrue(verified["valid"], verified["errors"])

    def test_interruption_after_publish_resumes(self) -> None:
        self._write_embedded(scan_status="pass")
        with patch.object(
            CentralStore,
            "commit_identity",
            side_effect=RuntimeError("simulated crash before registration"),
        ):
            with self.assertRaises(RuntimeError):
                migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)

        # Published generation exists but is unregistered; embedded source intact.
        self.assertTrue((self.skill_dir / ".skill-meta").is_dir())
        self.assertEqual(self.store.list_identities(), [])
        plan = self.store.plan_identity(self.skill_dir, create=True)
        assert plan is not None
        published = self.store.generation_dir(plan)
        self.assertTrue((published / "activation.json").is_file())

        report = migrate_skill_to_central(
            self.skill_dir, self.backend, store=self.store
        )
        self.assertFalse(report["alreadyMigrated"])
        self.assertFalse((self.skill_dir / ".skill-meta").exists())
        verified = verify_central_skill(self.skill_dir, self.backend, store=self.store)
        self.assertTrue(verified["valid"], verified["errors"])

    def test_verify_detects_tampered_snapshot(self) -> None:
        self._write_embedded(scan_status="pass")
        migrate_skill_to_central(self.skill_dir, self.backend, store=self.store)
        identity = self.store.plan_identity(self.skill_dir, create=False)
        assert identity is not None
        snap = self.store.generation_dir(identity) / "snapshots" / "v000001" / "run.sh"
        snap.write_text("tampered\n", encoding="utf-8")
        result = verify_central_skill(self.skill_dir, self.backend, store=self.store)
        self.assertFalse(result["valid"])

    def test_activation_contract_null_target(self) -> None:
        identity = self.store.plan_identity(self.skill_dir, create=True)
        assert identity is not None
        contract = central_activation_contract(identity, None)
        self.assertEqual(contract["schemaVersion"], 2)
        self.assertIsNone(contract["target"])
        self.assertEqual(contract["skillId"], identity.skill_id)


if __name__ == "__main__":
    unittest.main()
