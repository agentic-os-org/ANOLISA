"""External Central Ledger Store for skill-ledger.

The default ``embedded`` ledger keeps signed metadata inside each skill's
``.skill-meta/`` directory. That couples durable audit evidence to a path that
must also stay writable and must never collide with skill *content* hashing.

The optional ``central`` store moves every durable artifact outside all skill
discovery trees into ``$XDG_DATA_HOME/agent-sec/skill-ledger/store/``::

    store/
      registry.json
      skills/<opaque-skill-id>/
        identity.json
        generations/<generation-id>/
          latest.json
          versions/<version-id>.json
          snapshots/<version-id>/...
          activation.json

Skill ids are opaque tokens, never skill basenames, and a new generation is
allocated whenever the installed directory is replaced (observed through a
``dev:ino`` installation marker). Central manifests are signed schema-v2
manifests whose identity binds them to ``skillId`` / ``canonicalSkillDir`` /
``generationId``. Activation contracts are schema-v2 typed locators resolved
by SkillFS beneath the trusted store root.

The central store fails closed: it never falls back to embedded metadata and
never dual-writes. When the store root is unavailable every read reports no
artifacts and every write raises :class:`CentralStoreError`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_sec_cli.skill_ledger.config import (
    LEDGER_STORE_CENTRAL,
    LEDGER_STORE_EMBEDDED,
    resolve_ledger_store,
)
from agent_sec_cli.skill_ledger.core import version_chain
from agent_sec_cli.skill_ledger.core.file_hasher import (
    compute_snapshot_file_hashes,
    diff_file_hashes,
)
from agent_sec_cli.skill_ledger.core.manifest_integrity import (
    verify_manifest_authenticity,
)
from agent_sec_cli.skill_ledger.errors import SkillLedgerError
from agent_sec_cli.skill_ledger.models.manifest import (
    ManifestIdentity,
    ManifestSignature,
    SignedManifest,
)
from agent_sec_cli.skill_ledger.path_identity import (
    normalize_canonical_skill_dir,
)
from agent_sec_cli.skill_ledger.paths import get_data_dir
from agent_sec_cli.skill_ledger.signing.base import SigningBackend
from agent_sec_cli.skill_ledger.utils import utc_now_iso

REGISTRY_SCHEMA_VERSION = 1
IDENTITY_SCHEMA_VERSION = 2
ACTIVATION_SCHEMA_VERSION = 2

REGISTRY_JSON = "registry.json"
IDENTITY_JSON = "identity.json"
ACTIVATION_JSON = "activation.json"
SKILLS_DIR = "skills"
GENERATIONS_DIR = "generations"
VERSIONS_DIR = "versions"
SNAPSHOTS_DIR = "snapshots"
STAGING_DIR = ".staging"

_SKILL_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_GENERATION_RE = re.compile(r"^g(\d{6})$")
_VERSION_JSON_RE = re.compile(r"^v(\d{6})\.json$")
_VERSION_ID_RE = re.compile(r"^v\d{6}$")

_SNAPSHOT_EXCLUDED = frozenset({".skill-meta", ".git"})


class CentralStoreError(SkillLedgerError):
    """The central ledger store is missing, corrupt, or unavailable."""

    reason_code = "central_store_unavailable"

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        if reason_code is not None:
            self.reason_code = reason_code
        super().__init__(f"Central ledger store: {message}")


def central_store_root() -> Path:
    """Return the trusted central store root under the XDG data directory."""
    return get_data_dir() / "store"


def store_mode() -> str:
    """Return the configured ledger store mode."""
    return resolve_ledger_store()


@dataclass(frozen=True)
class SkillIdentity:
    """Immutable binding between a canonical skill dir and one generation."""

    skill_id: str
    canonical_skill_dir: str
    generation_id: str
    installation_marker: str

    def to_manifest_identity(self) -> ManifestIdentity:
        return ManifestIdentity(
            skillId=self.skill_id,
            canonicalSkillDir=self.canonical_skill_dir,
            generationId=self.generation_id,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "schemaVersion": IDENTITY_SCHEMA_VERSION,
            "skillId": self.skill_id,
            "canonicalSkillDir": self.canonical_skill_dir,
            "generationId": self.generation_id,
            "installationMarker": self.installation_marker,
            "updatedAt": utc_now_iso(),
        }


def installation_marker(canonical_dir: str | Path) -> str:
    """Return a ``dev:ino`` marker identifying the installed directory.

    A delete-and-recreate at the same path yields a new marker, which forces a
    new generation unless an explicit verified continuation is requested.
    """
    path = str(canonical_dir)
    try:
        info = os.stat(path)
    except OSError as exc:
        raise CentralStoreError(
            f"cannot stat skill directory {path}: {exc}",
            reason_code="central_skill_root_unavailable",
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise CentralStoreError(
            f"skill path is not a directory: {path}",
            reason_code="central_skill_root_unavailable",
        )
    return f"dev={info.st_dev}:ino={info.st_ino}"


def derive_skill_id(canonical_dir: str | Path) -> str:
    """Return a stable opaque skill id derived from the canonical path.

    The id is a hash, never the skill basename, and stays stable across retries
    so an interrupted migration resumes onto the same generation instead of
    leaving orphaned skill directories behind.
    """
    canonical = str(normalize_canonical_skill_dir(canonical_dir))
    digest = hashlib.sha256(
        b"agent-sec/skill-ledger/skill-id\0" + canonical.encode("utf-8")
    ).hexdigest()
    return digest[:32]


def central_activation_contract(
    identity: SkillIdentity,
    version_id: str | None,
) -> dict[str, Any]:
    """Return the schema-v2 activation contract for *identity*."""
    target = None
    if version_id is not None:
        target = {"kind": "snapshot", "versionId": version_id}
    return {
        "schemaVersion": ACTIVATION_SCHEMA_VERSION,
        "skillId": identity.skill_id,
        "generationId": identity.generation_id,
        "target": target,
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with open(fd, "wb") as fh:
            fh.write(payload)
            fh.write(b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise


class CentralStore:
    """Registry and layout resolver for the central store."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else central_store_root()

    # ── paths ────────────────────────────────────────────────

    @property
    def registry_path(self) -> Path:
        return self.root / REGISTRY_JSON

    @property
    def skills_dir(self) -> Path:
        return self.root / SKILLS_DIR

    @property
    def staging_dir(self) -> Path:
        return self.root / STAGING_DIR

    def skill_dir(self, skill_id: str) -> Path:
        return self.skills_dir / skill_id

    def generation_dir(self, identity: SkillIdentity) -> Path:
        return (
            self.skill_dir(identity.skill_id) / GENERATIONS_DIR / identity.generation_id
        )

    # ── root / registry ──────────────────────────────────────

    def ensure_root(self) -> Path:
        """Create the store root and staging directory, failing closed on I/O error."""
        try:
            self.skills_dir.mkdir(parents=True, exist_ok=True)
            self.staging_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CentralStoreError(
                f"cannot create store root {self.root}: {exc}",
                reason_code="central_store_unwritable",
            ) from exc
        if not os.access(self.root, os.W_OK | os.X_OK):
            raise CentralStoreError(
                f"store root is not writable: {self.root}",
                reason_code="central_store_unwritable",
            )
        return self.root

    def load_registry(self) -> dict[str, Any]:
        """Load ``registry.json``; a missing file is an empty registry."""
        path = self.registry_path
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return self._empty_registry()
        except OSError as exc:
            raise CentralStoreError(
                f"cannot stat registry {path}: {exc}",
                reason_code="central_store_unavailable",
            ) from exc
        if not stat.S_ISREG(mode):
            raise CentralStoreError(
                "registry.json is not a regular file",
                reason_code="central_registry_invalid",
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CentralStoreError(
                f"registry.json is unreadable or corrupt: {exc}",
                reason_code="central_registry_invalid",
            ) from exc
        if not isinstance(data, dict):
            raise CentralStoreError(
                "registry.json must be a JSON object",
                reason_code="central_registry_invalid",
            )
        if data.get("schemaVersion") != REGISTRY_SCHEMA_VERSION:
            raise CentralStoreError(
                "registry.json has an unsupported schemaVersion",
                reason_code="central_registry_invalid",
            )
        skills = data.get("skills")
        if not isinstance(skills, dict):
            raise CentralStoreError(
                "registry.json is missing a skills object",
                reason_code="central_registry_invalid",
            )
        return data

    def _empty_registry(self) -> dict[str, Any]:
        return {"schemaVersion": REGISTRY_SCHEMA_VERSION, "skills": {}}

    def save_registry(self, registry: dict[str, Any]) -> None:
        self.ensure_root()
        try:
            _atomic_write_json(self.registry_path, registry)
        except OSError as exc:
            raise CentralStoreError(
                f"cannot write registry.json: {exc}",
                reason_code="central_store_unwritable",
            ) from exc

    def _skill_id_for(self, registry: dict[str, Any], canonical: str) -> str | None:
        for skill_id, entry in registry.get("skills", {}).items():
            if isinstance(entry, dict) and entry.get("canonicalSkillDir") == canonical:
                return skill_id
        return None

    # ── identity ─────────────────────────────────────────────

    def plan_identity(
        self,
        canonical_dir: str | Path,
        *,
        create: bool,
    ) -> SkillIdentity | None:
        """Resolve the identity for *canonical_dir* without writing anything.

        On a new directory (or a reused path whose installation marker changed)
        a caller with ``create=True`` receives a fresh generation; otherwise it
        receives ``None`` and must not read embedded metadata as a fallback.
        """
        canonical = str(normalize_canonical_skill_dir(canonical_dir))
        registry = self.load_registry()
        skill_id = self._skill_id_for(registry, canonical)

        if skill_id is None:
            if not create:
                return None
            marker = installation_marker(canonical)
            return SkillIdentity(
                skill_id=derive_skill_id(canonical),
                canonical_skill_dir=canonical,
                generation_id="g000001",
                installation_marker=marker,
            )

        entry = registry["skills"][skill_id]
        marker = installation_marker(canonical)
        current_gen = str(entry.get("generationId", "g000001"))
        if entry.get("installationMarker") == marker:
            return SkillIdentity(skill_id, canonical, current_gen, marker)
        if not create:
            return None
        return SkillIdentity(
            skill_id=skill_id,
            canonical_skill_dir=canonical,
            generation_id=self._next_generation_id(skill_id, current_gen),
            installation_marker=marker,
        )

    def commit_identity(self, identity: SkillIdentity) -> None:
        """Persist *identity* as the current generation for its skill id."""
        self.ensure_root()
        identity_path = self.skill_dir(identity.skill_id) / IDENTITY_JSON
        try:
            _atomic_write_json(identity_path, identity.to_json())
        except OSError as exc:
            raise CentralStoreError(
                f"cannot write identity.json: {exc}",
                reason_code="central_store_unwritable",
            ) from exc

        registry = self.load_registry()
        registry["skills"][identity.skill_id] = {
            "canonicalSkillDir": identity.canonical_skill_dir,
            "generationId": identity.generation_id,
            "installationMarker": identity.installation_marker,
            "updatedAt": utc_now_iso(),
        }
        self.save_registry(registry)

    def resolve_identity(
        self,
        canonical_dir: str | Path,
        *,
        create: bool,
    ) -> SkillIdentity | None:
        """Resolve and (when creating) persist the identity for a skill dir."""
        identity = self.plan_identity(canonical_dir, create=create)
        if identity is not None and create:
            self.commit_identity(identity)
        return identity

    def _next_generation_id(self, skill_id: str, current_gen: str) -> str:
        highest = int(current_gen[1:]) if _GENERATION_RE.match(current_gen) else 0
        generations = self.skill_dir(skill_id) / GENERATIONS_DIR
        if generations.is_dir():
            for entry in os.scandir(generations):
                match = _GENERATION_RE.match(entry.name)
                if match:
                    highest = max(highest, int(match.group(1)))
        return f"g{highest + 1:06d}"

    def layout(
        self,
        canonical_dir: str | Path,
        *,
        create: bool,
    ) -> "LedgerLayout":
        """Return the layout for a skill, or an inert unregistered layout."""
        canonical = normalize_canonical_skill_dir(canonical_dir)
        identity = self.plan_identity(canonical, create=create)
        if identity is None:
            return LedgerLayout.central_unregistered(self.root, canonical)
        return LedgerLayout.central(self.root, identity, canonical)

    def list_identities(self) -> list[SkillIdentity]:
        registry = self.load_registry()
        identities: list[SkillIdentity] = []
        for skill_id, entry in sorted(registry.get("skills", {}).items()):
            if not isinstance(entry, dict):
                continue
            identities.append(
                SkillIdentity(
                    skill_id=skill_id,
                    canonical_skill_dir=str(entry.get("canonicalSkillDir", "")),
                    generation_id=str(entry.get("generationId", "")),
                    installation_marker=str(entry.get("installationMarker", "")),
                )
            )
        return identities


@dataclass
class LedgerLayout:
    """Storage-layout facade shared by the embedded and central stores.

    Embedded paths are delegated to :mod:`version_chain` so behavior and bytes
    stay identical to pre-central releases. Central paths live under the
    resolved generation directory and are inert when the skill is unregistered.
    """

    mode: str
    content_dir: Path
    meta_root: Path | None
    identity: SkillIdentity | None = None
    generation_root: Path | None = None
    registered: bool = True

    # ── constructors ─────────────────────────────────────────

    @classmethod
    def embedded(cls, content_dir: str | Path) -> "LedgerLayout":
        path = Path(content_dir)
        return cls(
            mode=LEDGER_STORE_EMBEDDED,
            content_dir=path,
            meta_root=version_chain.skill_meta_path(path),
            identity=None,
            generation_root=None,
            registered=True,
        )

    @classmethod
    def central(
        cls,
        store_root: Path,
        identity: SkillIdentity,
        content_dir: str | Path,
        *,
        generation_root: Path | None = None,
    ) -> "LedgerLayout":
        if generation_root is None:
            generation_root = (
                store_root
                / SKILLS_DIR
                / identity.skill_id
                / GENERATIONS_DIR
                / identity.generation_id
            )
        return cls(
            mode=LEDGER_STORE_CENTRAL,
            content_dir=Path(content_dir),
            meta_root=generation_root,
            identity=identity,
            generation_root=generation_root,
            registered=True,
        )

    @classmethod
    def central_unregistered(
        cls,
        store_root: Path,
        content_dir: str | Path,
    ) -> "LedgerLayout":
        return cls(
            mode=LEDGER_STORE_CENTRAL,
            content_dir=Path(content_dir),
            meta_root=None,
            identity=None,
            generation_root=None,
            registered=False,
        )

    @property
    def is_central(self) -> bool:
        return self.mode == LEDGER_STORE_CENTRAL

    # ── paths ────────────────────────────────────────────────

    def meta_dir(self) -> Path:
        """Return the durable metadata root for this layout."""
        return self._require_meta()

    def _require_meta(self) -> Path:
        if self.meta_root is None:
            raise CentralStoreError(
                "skill is not registered in the central store; run "
                "'agent-sec-cli skill-ledger store-migrate' first",
                reason_code="central_skill_not_registered",
            )
        return self.meta_root

    def latest_json(self) -> Path:
        return self._require_meta() / version_chain.LATEST_JSON

    def versions_dir(self) -> Path:
        return self._require_meta() / VERSIONS_DIR

    def snapshots_dir(self) -> Path:
        if not self.is_central:
            return self.versions_dir()
        return self._require_meta() / SNAPSHOTS_DIR

    def version_json(self, version_id: str) -> Path:
        return self.versions_dir() / f"{version_id}.json"

    def snapshot_dir(self, version_id: str) -> Path:
        if not self.is_central:
            return version_chain.snapshot_dir_path(self.content_dir, version_id)
        return self.snapshots_dir() / version_id

    def activation_json(self) -> Path:
        if not self.is_central:
            return self._require_meta() / ACTIVATION_JSON
        return self._require_meta() / ACTIVATION_JSON

    def ensure(self) -> Path:
        """Create the metadata directories and return the meta root."""
        meta = self._require_meta()
        if not self.is_central:
            return version_chain.ensure_skill_meta(self.content_dir)
        try:
            self.versions_dir().mkdir(parents=True, exist_ok=True)
            self.snapshots_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CentralStoreError(
                f"cannot create generation directory {meta}: {exc}",
                reason_code="central_store_unwritable",
            ) from exc
        return meta

    # ── manifest I/O ─────────────────────────────────────────

    def load_latest(self) -> SignedManifest | None:
        if not self.registered:
            return None
        if not self.is_central:
            return version_chain.load_latest_manifest(self.content_dir)
        return self._load_manifest_file(self.latest_json())

    def load_version(self, version_id: str) -> SignedManifest | None:
        if not self.registered or not _VERSION_ID_RE.fullmatch(version_id):
            return None
        if not self.is_central:
            return version_chain.load_version_manifest(self.content_dir, version_id)
        return self._load_manifest_file(self.version_json(version_id))

    def save_manifest(
        self,
        manifest: SignedManifest,
        *,
        write_version: bool = True,
    ) -> None:
        if not self.registered:
            self._require_meta()
        if not self.is_central:
            version_chain.save_manifest(
                self.content_dir, manifest, write_version=write_version
            )
            return
        self.ensure()
        if write_version:
            manifest.write_to_file(str(self.version_json(manifest.versionId)))
        manifest.write_to_file(str(self.latest_json()))

    @staticmethod
    def _load_manifest_file(path: Path) -> SignedManifest | None:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            return None
        return SignedManifest.from_file(str(path))

    # ── version ids ──────────────────────────────────────────

    def list_version_ids(self) -> list[str]:
        if not self.registered:
            return []
        if not self.is_central:
            return version_chain.list_version_ids(self.content_dir)
        return self._scan_version_ids(include_snapshots=False)

    def list_version_artifact_ids(self) -> list[str]:
        if not self.registered:
            return []
        if not self.is_central:
            return version_chain.list_version_artifact_ids(self.content_dir)
        return self._scan_version_ids(include_snapshots=True)

    def _scan_version_ids(self, *, include_snapshots: bool) -> list[str]:
        ids: set[str] = set()
        vdir = self.versions_dir()
        if vdir.is_dir():
            for entry in os.scandir(vdir):
                match = _VERSION_JSON_RE.match(entry.name)
                if match:
                    ids.add(f"v{match.group(1)}")
        if include_snapshots:
            sdir = self.snapshots_dir()
            if sdir.is_dir():
                for entry in os.scandir(sdir):
                    if _VERSION_ID_RE.fullmatch(entry.name):
                        ids.add(entry.name)
        return sorted(ids)

    def next_version_id(self, *, after_version_id: str | None = None) -> str:
        if not self.is_central:
            return version_chain.next_version_id(
                self.content_dir, after_version_id=after_version_id
            )
        existing = set(self.list_version_artifact_ids())
        start = int(after_version_id[1:]) + 1 if after_version_id else 1
        for number in range(start, 1_000_000):
            candidate = f"v{number:06d}"
            if candidate not in existing:
                return candidate
        raise CentralStoreError(
            "version id space exhausted", reason_code="central_version_overflow"
        )

    # ── snapshots ────────────────────────────────────────────

    def create_snapshot(self, version_id: str) -> Path:
        if not self.is_central:
            return version_chain.create_snapshot(self.content_dir, version_id)
        self.ensure()
        dst = self.snapshot_dir(version_id)
        if dst.exists():
            raise CentralStoreError(
                f"snapshot already exists for version {version_id}",
                reason_code="central_snapshot_exists",
            )
        copy_skill_tree(self.content_dir, dst)
        return dst


def copy_skill_tree(src: str | Path, dst: str | Path) -> Path:
    """Copy skill content into *dst*, skipping metadata, VCS, and symlinks."""
    source = Path(src)
    target = Path(dst)
    target.mkdir(parents=True, exist_ok=False)
    for entry in sorted(source.rglob("*")):
        if entry.is_symlink():
            continue
        rel = entry.relative_to(source)
        if any(part in _SNAPSHOT_EXCLUDED for part in rel.parts):
            continue
        out = target / rel
        if entry.is_dir():
            out.mkdir(parents=True, exist_ok=True)
        elif entry.is_file():
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry, out)
    return target


def ledger_layout(
    content_dir: str | Path,
    *,
    mode: str | None = None,
    store: CentralStore | None = None,
    create: bool = False,
) -> LedgerLayout:
    """Return the active storage layout for *content_dir*."""
    resolved_mode = mode if mode is not None else store_mode()
    if resolved_mode == LEDGER_STORE_EMBEDDED:
        return LedgerLayout.embedded(content_dir)
    if resolved_mode != LEDGER_STORE_CENTRAL:
        raise CentralStoreError(
            f"unsupported ledger store mode {resolved_mode!r}",
            reason_code="central_store_mode_invalid",
        )
    central = store if store is not None else CentralStore()
    return central.layout(content_dir, create=create)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _verify_chain(
    layout: LedgerLayout,
    backend: SigningBackend,
    *,
    skill_name: str,
    verify_snapshots: bool = True,
) -> dict[str, Any]:
    """Verify every version, the parent chain, latest, and activation."""
    errors: list[str] = []
    identity = layout.identity
    expected_identity = (
        identity.to_manifest_identity() if identity is not None else None
    )

    version_ids = layout.list_version_artifact_ids()
    manifests: dict[str, SignedManifest | None] = {}
    authenticated: dict[str, bool] = {}

    for vid in version_ids:
        try:
            manifest = layout.load_version(vid)
        except (ValueError, json.JSONDecodeError):
            manifests[vid] = None
            authenticated[vid] = False
            errors.append(f"{vid}: version manifest is corrupt")
            continue
        if manifest is None:
            manifests[vid] = None
            authenticated[vid] = False
            errors.append(f"{vid}: version manifest is missing")
            continue
        manifests[vid] = manifest
        valid, error = verify_manifest_authenticity(
            manifest,
            backend,
            expected_skill_name=skill_name,
            expected_version_id=vid,
            expected_identity=expected_identity,
        )
        authenticated[vid] = valid
        if not valid:
            errors.append(f"{vid}: {error}")
            continue
        if verify_snapshots and not _snapshot_matches(layout, vid, manifest):
            errors.append(f"{vid}: snapshot is missing or does not match manifest")

    positions = {vid: index for index, vid in enumerate(version_ids)}
    for vid in version_ids:
        manifest = manifests.get(vid)
        if manifest is None or not authenticated.get(vid, False):
            continue
        parent_id = manifest.previousVersionId
        parent_sig = manifest.previousManifestSignature
        if parent_id is None and parent_sig is None:
            continue
        if parent_id is None or parent_sig is None:
            errors.append(f"{vid}: chain linkage is incomplete")
            continue
        parent_position = positions.get(parent_id)
        parent = manifests.get(parent_id)
        if parent_position is None or parent_position >= positions[vid]:
            errors.append(f"{vid}: parent version does not exist before it")
            continue
        if parent is None or not authenticated.get(parent_id, False):
            errors.append(f"{vid}: parent version is not authenticated")
            continue
        if parent.signature is None or parent_sig != parent.signature.value:
            errors.append(f"{vid}: parent signature does not match")

    latest = layout.load_latest()
    if latest is None:
        if version_ids:
            errors.append("latest.json is missing while versions exist")
    else:
        if not version_ids:
            errors.append("latest.json exists without any version artifacts")
        elif latest.versionId != version_ids[-1]:
            errors.append("latest.json does not reference the newest version")
        elif manifests.get(latest.versionId) != latest:
            errors.append("latest.json does not match its version artifact")

    activation = _read_activation(layout.activation_json())
    activation_error = _validate_activation(
        activation, identity, manifests, authenticated
    )
    if activation_error is not None:
        errors.append(activation_error)

    return {
        "valid": not errors,
        "versionsChecked": len(version_ids),
        "errors": errors,
        "activation": activation,
    }


def _snapshot_matches(
    layout: LedgerLayout,
    version_id: str,
    manifest: SignedManifest,
) -> bool:
    snap = layout.snapshot_dir(version_id)
    if not snap.is_dir():
        return False
    try:
        hashes = compute_snapshot_file_hashes(str(snap))
    except ValueError:
        return False
    return bool(diff_file_hashes(manifest.fileHashes, hashes)["match"])


def _read_activation(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _validate_activation(
    activation: dict[str, Any] | None,
    identity: SkillIdentity | None,
    manifests: dict[str, SignedManifest | None],
    authenticated: dict[str, bool],
) -> str | None:
    if activation is None:
        return "activation.json is missing or corrupt"
    if activation.get("schemaVersion") != ACTIVATION_SCHEMA_VERSION:
        return "activation.json has an unsupported schemaVersion"
    if identity is None:
        return "activation.json cannot be validated without a skill identity"
    if activation.get("skillId") != identity.skill_id:
        return "activation.json skillId does not match the store identity"
    if activation.get("generationId") != identity.generation_id:
        return "activation.json generationId does not match the store identity"
    target = activation.get("target")
    if target is None:
        return None
    if not isinstance(target, dict) or target.get("kind") != "snapshot":
        return "activation.json target has an unsupported kind"
    version_id = target.get("versionId")
    if not isinstance(version_id, str) or not _VERSION_ID_RE.fullmatch(version_id):
        return "activation.json target is not a canonical snapshot locator"
    if manifests.get(version_id) is None or not authenticated.get(version_id, False):
        return "activation.json targets an unverified snapshot"
    return None


def verify_central_skill(
    skill_dir: str | Path,
    backend: SigningBackend,
    *,
    store: CentralStore | None = None,
) -> dict[str, Any]:
    """Verify the central store state for one skill directory."""
    central = store if store is not None else CentralStore()
    canonical = normalize_canonical_skill_dir(skill_dir)
    identity = central.plan_identity(canonical, create=False)
    if identity is None:
        return {
            "canonicalSkillDir": str(canonical),
            "registered": False,
            "valid": False,
            "errors": ["skill is not registered in the central store"],
        }
    layout = LedgerLayout.central(central.root, identity, canonical)
    result = _verify_chain(
        layout,
        backend,
        skill_name=canonical.name,
        verify_snapshots=True,
    )
    return {
        "canonicalSkillDir": str(canonical),
        "registered": True,
        "skillId": identity.skill_id,
        "generationId": identity.generation_id,
        **result,
    }


# ---------------------------------------------------------------------------
# Migration: embedded (.skill-meta) -> central store
# ---------------------------------------------------------------------------


def _load_embedded_versions(
    canonical: Path,
    backend: SigningBackend,
    *,
    skill_name: str,
) -> list[SignedManifest]:
    """Verify the embedded chain and return its manifests in ascending order."""
    embedded = LedgerLayout.embedded(canonical)
    version_ids = embedded.list_version_artifact_ids()
    if not version_ids:
        raise CentralStoreError(
            "embedded ledger has no version artifacts to migrate",
            reason_code="migration_source_empty",
        )
    versions: list[SignedManifest] = []
    for vid in version_ids:
        manifest = embedded.load_version(vid)
        if manifest is None:
            raise CentralStoreError(
                f"embedded version {vid} is missing",
                reason_code="migration_source_invalid",
            )
        valid, error = verify_manifest_authenticity(
            manifest,
            backend,
            expected_skill_name=skill_name,
            expected_version_id=vid,
            expected_identity=None,
        )
        if not valid:
            raise CentralStoreError(
                f"embedded version {vid} failed verification: {error}",
                reason_code="migration_source_invalid",
            )
        if not _snapshot_matches(embedded, vid, manifest):
            raise CentralStoreError(
                f"embedded snapshot {vid} is missing or mismatched",
                reason_code="migration_source_invalid",
            )
        versions.append(manifest)

    latest = embedded.load_latest()
    if latest is None or latest.versionId != versions[-1].versionId:
        raise CentralStoreError(
            "embedded latest.json does not name the newest version",
            reason_code="migration_source_invalid",
        )
    return versions


def _sign_v2(
    manifest: SignedManifest,
    backend: SigningBackend,
    identity: SkillIdentity,
    *,
    previous_version_id: str | None,
    previous_signature: str | None,
) -> SignedManifest:
    migrated = manifest.model_copy(deep=True)
    migrated.schemaVersion = 2
    migrated.identity = identity.to_manifest_identity()
    migrated.previousVersionId = previous_version_id
    migrated.previousManifestSignature = previous_signature
    migrated.manifestHash = ""
    migrated.signature = None
    migrated.manifestHash = migrated.compute_manifest_hash()
    value, fingerprint = backend.sign(migrated.manifestHash.encode("utf-8"))
    migrated.signature = ManifestSignature(
        algorithm=backend.name,
        value=value,
        keyFingerprint=fingerprint,
    )
    return migrated


def _activation_version(versions: list[SignedManifest]) -> str | None:
    newest = versions[-1]
    if newest.scanStatus not in {"pass", "warn"}:
        return None
    decision = newest.userDecision
    if decision is not None and decision.action == "block":
        return None
    return newest.versionId


def _write_staged_generation(
    layout: LedgerLayout,
    embedded: LedgerLayout,
    versions: list[SignedManifest],
    backend: SigningBackend,
    identity: SkillIdentity,
) -> None:
    layout.ensure()
    previous_signature: str | None = None
    for index, manifest in enumerate(versions):
        if index == 0:
            previous_id = manifest.previousVersionId
            previous_signature_arg = None
        else:
            previous_id = versions[index - 1].versionId
            previous_signature_arg = previous_signature
        migrated = _sign_v2(
            manifest,
            backend,
            identity,
            previous_version_id=previous_id,
            previous_signature=previous_signature_arg,
        )
        layout.save_manifest(migrated)
        src = embedded.snapshot_dir(manifest.versionId)
        dst = layout.snapshot_dir(manifest.versionId)
        if dst.exists():
            shutil.rmtree(dst)
        copy_skill_tree(src, dst)
        previous_signature = migrated.signature.value if migrated.signature else None

    target = _activation_version(versions)
    _atomic_write_json(
        layout.activation_json(), central_activation_contract(identity, target)
    )


def _remove_embedded(canonical: Path) -> None:
    meta = version_chain.skill_meta_path(canonical)
    if meta.exists():
        shutil.rmtree(meta)
    removexattr = getattr(os, "removexattr", None)
    if removexattr is not None:
        try:
            removexattr(str(canonical), "user.agent_sec.skill_ledger.activation")
        except OSError:
            pass


def migrate_skill_to_central(
    skill_dir: str | Path,
    backend: SigningBackend,
    *,
    store: CentralStore | None = None,
    remove_embedded: bool = True,
) -> dict[str, Any]:
    """Migrate one skill from the embedded ``.skill-meta`` store to central.

    The flow verifies the embedded chain, stages a signed schema-v2 generation,
    publishes it atomically, re-verifies the published generation, and only then
    removes the old ``.skill-meta`` directory. Interruptions leave either the
    untouched embedded state or a verifiable central generation.
    """
    central = store if store is not None else CentralStore()
    canonical = normalize_canonical_skill_dir(skill_dir)
    if not canonical.is_dir():
        raise CentralStoreError(
            f"skill directory does not exist: {canonical}",
            reason_code="central_skill_root_unavailable",
        )
    skill_name = canonical.name

    existing = central.plan_identity(canonical, create=False)
    if existing is not None:
        verified = verify_central_skill(canonical, backend, store=central)
        if verified["valid"]:
            removed = False
            if remove_embedded and version_chain.skill_meta_path(canonical).exists():
                _remove_embedded(canonical)
                removed = True
            return {
                "canonicalSkillDir": str(canonical),
                "alreadyMigrated": True,
                "skillId": existing.skill_id,
                "generationId": existing.generation_id,
                "versionsImported": verified["versionsChecked"],
                "removedEmbedded": removed,
            }

    embedded = LedgerLayout.embedded(canonical)
    if not version_chain.skill_meta_path(canonical).is_dir():
        raise CentralStoreError(
            "no embedded .skill-meta directory to migrate",
            reason_code="migration_source_missing",
        )
    versions = _load_embedded_versions(canonical, backend, skill_name=skill_name)

    identity = central.plan_identity(canonical, create=True)
    assert identity is not None
    central.ensure_root()
    final_generation = central.generation_dir(identity)
    if final_generation.exists():
        # Unregistered leftover from an interrupted attempt; the embedded
        # source is still intact, so restart from a clean generation.
        shutil.rmtree(final_generation)

    staging = central.staging_dir / secrets.token_hex(16)
    staging_layout = LedgerLayout.central(
        central.root, identity, canonical, generation_root=staging
    )
    try:
        _write_staged_generation(staging_layout, embedded, versions, backend, identity)
        staged = _verify_chain(
            staging_layout, backend, skill_name=skill_name, verify_snapshots=True
        )
        if not staged["valid"]:
            raise CentralStoreError(
                "staged generation failed verification: " + "; ".join(staged["errors"]),
                reason_code="migration_stage_invalid",
            )
        final_generation.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, final_generation)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    central.commit_identity(identity)

    published = LedgerLayout.central(central.root, identity, canonical)
    result = _verify_chain(
        published, backend, skill_name=skill_name, verify_snapshots=True
    )
    if not result["valid"]:
        raise CentralStoreError(
            "published generation failed verification: " + "; ".join(result["errors"]),
            reason_code="migration_publish_invalid",
        )

    removed = False
    if remove_embedded:
        _remove_embedded(canonical)
        removed = True

    return {
        "canonicalSkillDir": str(canonical),
        "alreadyMigrated": False,
        "skillId": identity.skill_id,
        "generationId": identity.generation_id,
        "versionsImported": len(versions),
        "removedEmbedded": removed,
        "activation": result["activation"],
    }
