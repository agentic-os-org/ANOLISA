"""Shared manifest integrity helpers for skill-ledger core workflows."""

from agent_sec_cli.skill_ledger.errors import SignatureInvalidError
from agent_sec_cli.skill_ledger.models.manifest import (
    ManifestIdentity,
    SignedManifest,
)
from agent_sec_cli.skill_ledger.signing.base import SigningBackend

MANIFEST_HASH_MISMATCH_ERROR = "manifestHash does not match manifest content"
MISSING_SIGNATURE_ERROR = "Missing signature"
SIGNATURE_FALSE_ERROR = "signature verification returned false"
SIGNATURE_INVALID_ERROR = "signature verification failed"
SIGNATURE_ALGORITHM_MISMATCH_ERROR = "signature algorithm does not match backend"
SKILL_NAME_MISMATCH_ERROR = "manifest skillName does not match the resolved skill"
VERSION_ID_MISMATCH_ERROR = "manifest versionId does not match the stored version"
UNSUPPORTED_SCHEMA_ERROR = "manifest schemaVersion is not supported"
SCHEMA_IDENTITY_REQUIRED_ERROR = "manifest schemaVersion 2 requires a signed identity"
SCHEMA_IDENTITY_UNEXPECTED_ERROR = "manifest schemaVersion 1 must not carry an identity"
CENTRAL_SCHEMA_REQUIRED_ERROR = "central store requires manifest schemaVersion 2"
CENTRAL_IDENTITY_MISMATCH_ERROR = "manifest identity does not match the central store"
IDENTITY_MISMATCH_ERROR = "manifest identity does not match the resolved skill"


def _identity_matches(
    manifest_identity: ManifestIdentity | None,
    expected: ManifestIdentity,
) -> bool:
    if manifest_identity is None:
        return False
    return (
        manifest_identity.skillId == expected.skillId
        and manifest_identity.generationId == expected.generationId
        and manifest_identity.canonicalSkillDir == expected.canonicalSkillDir
    )


def _schema_identity_error(
    manifest: SignedManifest,
    expected_identity: ManifestIdentity | None,
) -> str | None:
    """Reject cross-store manifests before binding signed identity to storage."""
    if manifest.schemaVersion not in (1, 2):
        return UNSUPPORTED_SCHEMA_ERROR
    if manifest.schemaVersion == 2 and manifest.identity is None:
        return SCHEMA_IDENTITY_REQUIRED_ERROR
    if manifest.schemaVersion == 1 and manifest.identity is not None:
        return SCHEMA_IDENTITY_UNEXPECTED_ERROR
    if expected_identity is not None:
        if manifest.schemaVersion != 2:
            return CENTRAL_SCHEMA_REQUIRED_ERROR
        if not _identity_matches(manifest.identity, expected_identity):
            return CENTRAL_IDENTITY_MISMATCH_ERROR
    elif manifest.schemaVersion == 2:
        # A schema-v2 manifest is only valid against a central identity; seeing
        # it in the embedded store means the artifact was moved or replayed.
        return CENTRAL_IDENTITY_MISMATCH_ERROR
    return None


def _manifest_hash_error(manifest: SignedManifest) -> str | None:
    """Return a diagnostic string when ``manifestHash`` is not self-consistent."""
    if manifest.manifestHash != manifest.compute_manifest_hash():
        return MANIFEST_HASH_MISMATCH_ERROR
    return None


def _verify_manifest_signature(
    manifest: SignedManifest,
    backend: SigningBackend,
) -> tuple[bool, str | None]:
    """Verify the manifest signature with strict bool/exception handling."""
    if manifest.signature is None:
        return False, MISSING_SIGNATURE_ERROR
    if manifest.signature.algorithm != backend.name:
        return False, SIGNATURE_ALGORITHM_MISMATCH_ERROR

    try:
        verified = backend.verify(
            manifest.manifestHash.encode("utf-8"),
            manifest.signature.value,
            manifest.signature.keyFingerprint,
        )
    except SignatureInvalidError:
        # Backends may include attacker-controlled fingerprints or signature
        # bytes in their exception text. Keep public tamper diagnostics stable.
        return False, SIGNATURE_INVALID_ERROR

    if verified is not True:
        return False, SIGNATURE_FALSE_ERROR
    return True, None


def verify_manifest_authenticity(
    manifest: SignedManifest,
    backend: SigningBackend,
    *,
    expected_skill_name: str,
    expected_version_id: str | None = None,
    expected_identity: ManifestIdentity | None = None,
) -> tuple[bool, str | None]:
    """Verify integrity before binding signed identity to its storage context.

    ``expected_identity`` binds a schema-v2 (central) manifest to its resolved
    skill id and generation. When it is ``None`` the caller is the embedded
    store, which rejects schema-v2 manifests outright.
    """
    hash_error = _manifest_hash_error(manifest)
    if hash_error is not None:
        return False, hash_error

    identity_error = _schema_identity_error(manifest, expected_identity)
    if identity_error is not None:
        return False, identity_error

    valid, error = _verify_manifest_signature(manifest, backend)
    if not valid:
        return False, error

    if manifest.skillName != expected_skill_name:
        return False, SKILL_NAME_MISMATCH_ERROR
    if expected_version_id is not None and manifest.versionId != expected_version_id:
        return False, VERSION_ID_MISMATCH_ERROR
    return True, None
