#!/usr/bin/env python3
"""Skill integrity verifier - Manifest + PGP signature verification."""

import argparse
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal, NotRequired, TypedDict

try:
    import pgpy
except ImportError:
    pgpy = None

from agent_sec_cli.asset_verify.errors import (
    ErrConfigInvalid,
    ErrConfigMissing,
    ErrHashMismatch,
    ErrManifestMissing,
    ErrNoTrustedKeys,
    ErrSigInvalid,
    ErrSigMissing,
    ErrUnexpectedFile,
)

SCRIPT_DIR = Path(__file__).parent.resolve()
DEFAULT_CONFIG = SCRIPT_DIR / "config.conf"
DEFAULT_TRUSTED_KEYS_DIR = SCRIPT_DIR / "trusted-keys"

# Check if system gpg is available (prefer 'gpg', fall back to 'gpg2' on RHEL/Alinux)
GPG_BIN = shutil.which("gpg") or shutil.which("gpg2")

# Hidden directory inside each skill that holds signing artifacts
SIGNING_DIR = ".skill-meta"


VerificationOutcome = Literal["verified", "failed", "no_candidates"]


class VerificationConfig(TypedDict):
    """Parsed asset-verification configuration."""

    skills_dirs: list[str]
    trusted_keys_dir: NotRequired[str]


class VerificationFailure(TypedDict):
    """One skill that failed verification."""

    name: str
    error: str


class SkillsDirectoryResult(TypedDict):
    """Verification result for one configured skills root."""

    checked: int
    passed: list[str]
    failed: list[VerificationFailure]


class VerificationResult(TypedDict):
    """Structured verification result shared by all entry points."""

    outcome: VerificationOutcome
    checked: int
    passed: list[str]
    failed: list[VerificationFailure]


def load_config(config_path: Path) -> VerificationConfig:
    """Load verification config file."""
    if not config_path.exists():
        raise ErrConfigMissing(str(config_path))

    config: VerificationConfig = {"skills_dirs": []}
    in_list = False

    with open(config_path, "r", encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if in_list:
                if line in ("]", "],"):
                    in_list = False
                else:
                    value = line.rstrip(",").strip()
                    if not value:
                        raise ErrConfigInvalid(
                            str(config_path), "empty skills_dir entry"
                        )
                    config["skills_dirs"].append(value)
            elif "=" in line:
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip()
                if key == "skills_dir":
                    if val == "[":
                        in_list = True
                    elif val == "[]":
                        continue
                    elif not val:
                        raise ErrConfigInvalid(
                            str(config_path), "empty skills_dir value"
                        )
                    elif val.startswith("[") or val.endswith("]"):
                        raise ErrConfigInvalid(
                            str(config_path),
                            f"unsupported skills_dir list syntax on line {line_number}",
                        )
                    else:
                        config["skills_dirs"].append(val)
                elif key == "trusted_keys_dir":
                    if not val:
                        raise ErrConfigInvalid(
                            str(config_path), "empty trusted_keys_dir value"
                        )
                    config["trusted_keys_dir"] = val
                else:
                    raise ErrConfigInvalid(
                        str(config_path),
                        f"unknown config key '{key}' on line {line_number}",
                    )
            else:
                raise ErrConfigInvalid(
                    str(config_path), f"malformed entry on line {line_number}"
                )

    if in_list:
        raise ErrConfigInvalid(str(config_path), "unterminated skills_dir list")
    return config


def load_trusted_keys(keys_dir: Path) -> list:
    """Load all trusted public keys from directory"""
    if not keys_dir.exists():
        raise ErrNoTrustedKeys(str(keys_dir))

    key_files = list(keys_dir.glob("*.asc"))
    if not key_files:
        raise ErrNoTrustedKeys(str(keys_dir))

    # If pgpy available, load key objects
    if pgpy is not None:
        keys = []
        for key_file in key_files:
            try:
                key, _ = pgpy.PGPKey.from_file(str(key_file))
                keys.append(key)
            except Exception:
                continue
        if keys:
            return keys

    # Fallback: return key file paths for gpg command (absolute paths)
    return [str(f.resolve()) for f in key_files]


def _unexpected_file(skill_name: str, file_path: str) -> ErrUnexpectedFile:
    return ErrUnexpectedFile(skill_name, file_path)


def _open_directory_path(path: str, skill_name: str) -> int:
    """Open a directory path one component at a time without following links."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    if not nofollow or not directory or os.open not in os.supports_dir_fd:
        raise _unexpected_file(skill_name, path)

    absolute_path = os.path.abspath(path)
    path_parts = Path(absolute_path).parts
    current_fd = os.open(os.path.sep, os.O_RDONLY | directory | nofollow)
    try:
        for part in path_parts[1:]:
            next_fd = os.open(
                part,
                os.O_RDONLY | directory | nofollow,
                dir_fd=current_fd,
            )
            if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                raise _unexpected_file(skill_name, path)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except OSError as error:
        os.close(current_fd)
        raise _unexpected_file(skill_name, path) from error
    except Exception:
        os.close(current_fd)
        raise


def _open_directory_at(
    parent_fd: int,
    name: str,
    skill_name: str,
    rel_path: str,
    allow_missing: bool = False,
) -> int:
    try:
        directory_fd = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
    except OSError as error:
        if allow_missing and error.errno == errno.ENOENT:
            raise
        raise _unexpected_file(skill_name, rel_path) from error

    if not stat.S_ISDIR(os.fstat(directory_fd).st_mode):
        os.close(directory_fd)
        raise _unexpected_file(skill_name, rel_path)
    return directory_fd


def _open_regular_file_at(
    parent_fd: int,
    name: str,
    skill_name: str,
    rel_path: str,
    allow_missing: bool = False,
) -> int:
    try:
        file_fd = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=parent_fd,
        )
    except OSError as error:
        if allow_missing and error.errno == errno.ENOENT:
            raise
        raise _unexpected_file(skill_name, rel_path) from error

    if not stat.S_ISREG(os.fstat(file_fd).st_mode):
        os.close(file_fd)
        raise _unexpected_file(skill_name, rel_path)
    return file_fd


def _validated_manifest_path(value: object, skill_name: str) -> list[str]:
    if not isinstance(value, str) or not value:
        raise _unexpected_file(skill_name, str(value))
    if "\\" in value or value.startswith("/") or "\x00" in value:
        raise _unexpected_file(skill_name, value)
    if len(value) >= 2 and value[0].isalpha() and value[1] == ":":
        raise _unexpected_file(skill_name, value)

    parts = value.split("/")
    if any(not part or part in (".", "..") for part in parts):
        raise _unexpected_file(skill_name, value)
    return parts


@contextmanager
def _open_manifest_file(root_fd: int, rel_path: str, skill_name: str) -> Iterator[int]:
    parts = _validated_manifest_path(rel_path, skill_name)
    current_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=current_fd,
                )
            except OSError as error:
                if error.errno == errno.ENOENT:
                    raise
                raise _unexpected_file(skill_name, rel_path) from error
            if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                os.close(next_fd)
                raise _unexpected_file(skill_name, rel_path)
            os.close(current_fd)
            current_fd = next_fd
        file_fd = _open_regular_file_at(
            current_fd, parts[-1], skill_name, rel_path, allow_missing=True
        )
    finally:
        os.close(current_fd)

    try:
        yield file_fd
    finally:
        os.close(file_fd)


def _hash_file_descriptor(file_fd: int) -> str:
    sha256 = hashlib.sha256()
    os.lseek(file_fd, 0, os.SEEK_SET)
    with os.fdopen(os.dup(file_fd), "rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(8192), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def compute_file_hash(file_path: str) -> str:
    """Compute SHA256 for a regular file opened without following symlinks."""
    parent_path, filename = os.path.split(os.path.abspath(file_path))
    skill_name = os.path.basename(parent_path) or parent_path
    parent_fd = _open_directory_path(parent_path, skill_name)
    try:
        file_fd = _open_regular_file_at(parent_fd, filename, skill_name, file_path)
    finally:
        os.close(parent_fd)
    try:
        return _hash_file_descriptor(file_fd)
    finally:
        os.close(file_fd)


def _is_hidden_manifest_path(rel_path: str) -> bool:
    """Return True if a manifest-relative path contains a hidden component."""
    return any(part.startswith(".") for part in Path(rel_path).parts)


def collect_signed_file_paths(skill_dir: str) -> set[str]:
    """Collect files that should be covered by a skill manifest.

    This mirrors ``sign-skill.sh``: regular files are included recursively, while
    hidden files and files in hidden directories such as ``.skill-meta`` are
    ignored.
    """
    skill_name = os.path.basename(os.path.normpath(skill_dir))
    root_fd = _open_directory_path(skill_dir, skill_name)
    try:
        return _collect_signed_file_paths_fd(root_fd, skill_name)
    finally:
        os.close(root_fd)


def _collect_signed_file_paths_fd(root_fd: int, skill_name: str) -> set[str]:
    signed_paths: set[str] = set()

    def collect(directory_fd: int, parent_parts: tuple[str, ...]) -> None:
        for name in os.listdir(directory_fd):
            rel_parts = (*parent_parts, name)
            rel_path = "/".join(rel_parts)
            try:
                metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as error:
                raise _unexpected_file(skill_name, rel_path) from error

            if stat.S_ISDIR(metadata.st_mode):
                child_fd = _open_directory_at(directory_fd, name, skill_name, rel_path)
                try:
                    collect(child_fd, rel_parts)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(metadata.st_mode):
                file_fd = _open_regular_file_at(
                    directory_fd, name, skill_name, rel_path
                )
                os.close(file_fd)
                if not _is_hidden_manifest_path(rel_path):
                    signed_paths.add(rel_path)
            else:
                raise _unexpected_file(skill_name, rel_path)

    collect(root_fd, ())
    return signed_paths


def verify_signature_gpg(
    manifest_path: str, sig_path: str, key_files: list, skill_name: str
) -> bool:
    """Verify PGP signature using system gpg command"""
    if not GPG_BIN:
        raise ErrSigInvalid(
            skill_name, "Neither pgpy nor gpg available for signature verification"
        )

    with tempfile.TemporaryDirectory() as gnupg_home:
        # Set proper permissions for GNUPGHOME (GPG requires 700)
        os.chmod(gnupg_home, 0o700)

        # Use GNUPGHOME env var for proper GPG 2.x isolation
        env = os.environ.copy()
        env["GNUPGHOME"] = gnupg_home

        # Import all trusted keys into temporary keyring
        import_failed = []
        for key_file in key_files:
            result = subprocess.run(
                [GPG_BIN, "--batch", "--yes", "--import", key_file],
                capture_output=True,
                check=False,
                env=env,
            )
            if result.returncode != 0:
                import_failed.append(key_file)

        if import_failed and len(import_failed) == len(key_files):
            raise ErrSigInvalid(skill_name, "Failed to import any trusted keys")

        # Verify signature with trust-model always to bypass trustdb issues
        result = subprocess.run(
            [
                GPG_BIN,
                "--batch",
                "--yes",
                "--trust-model",
                "always",
                "--verify",
                sig_path,
                manifest_path,
            ],
            capture_output=True,
            check=False,
            env=env,
        )

        if result.returncode == 0:
            return True

        raise ErrSigInvalid(skill_name, result.stderr.decode().strip())


def verify_signature(
    manifest_path: str, sig_path: str, trusted_keys: list, skill_name: str
) -> bool:
    """Verify PGP signature of manifest"""
    # Check if trusted_keys contains pgpy key objects or file paths
    if trusted_keys and isinstance(trusted_keys[0], str):
        # File paths - use gpg command
        return verify_signature_gpg(manifest_path, sig_path, trusted_keys, skill_name)

    if pgpy is None:
        return verify_signature_gpg(manifest_path, sig_path, [], skill_name)

    with open(manifest_path, "rb") as f:
        manifest_data = f.read()

    sig = pgpy.PGPSignature.from_file(sig_path)

    for key in trusted_keys:
        try:
            verification = key.verify(manifest_data, sig)
            if verification:
                return True
        except Exception:
            continue

    raise ErrSigInvalid(skill_name, "No trusted key could verify the signature")


def _validate_manifest_entries(
    manifest: dict, skill_name: str
) -> list[tuple[str, str]]:
    if not isinstance(manifest, dict) or not isinstance(
        manifest.get("files", []), list
    ):
        raise _unexpected_file(skill_name, "Manifest.json")

    entries: list[tuple[str, str]] = []
    manifest_paths: set[str] = set()
    for file_entry in manifest.get("files", []):
        if not isinstance(file_entry, dict):
            raise _unexpected_file(skill_name, "Manifest.json")
        rel_path = file_entry.get("path")
        _validated_manifest_path(rel_path, skill_name)
        expected_hash = file_entry.get("hash")
        if not isinstance(expected_hash, str):
            raise _unexpected_file(skill_name, str(rel_path))
        if rel_path in manifest_paths:
            raise _unexpected_file(skill_name, rel_path)
        manifest_paths.add(rel_path)
        entries.append((rel_path, expected_hash))
    return entries


def _verify_manifest_hashes_fd(root_fd: int, manifest: dict, skill_name: str) -> None:
    entries = _validate_manifest_entries(manifest, skill_name)
    manifest_paths = {rel_path for rel_path, _ in entries}

    for rel_path, expected_hash in entries:
        try:
            with _open_manifest_file(root_fd, rel_path, skill_name) as file_fd:
                actual_hash = _hash_file_descriptor(file_fd)
        except FileNotFoundError as error:
            raise ErrHashMismatch(
                skill_name, rel_path, expected_hash, "<FILE_MISSING>"
            ) from error
        if actual_hash != expected_hash:
            raise ErrHashMismatch(skill_name, rel_path, expected_hash, actual_hash)

    for rel_path in sorted(
        _collect_signed_file_paths_fd(root_fd, skill_name) - manifest_paths
    ):
        raise ErrUnexpectedFile(skill_name, rel_path)


def verify_manifest_hashes(skill_dir: str, manifest: dict, skill_name: str) -> None:
    """Verify manifest hashes and reject unsigned or unsafe files."""
    _validate_manifest_entries(manifest, skill_name)
    root_fd = _open_directory_path(skill_dir, skill_name)
    try:
        _verify_manifest_hashes_fd(root_fd, manifest, skill_name)
    finally:
        os.close(root_fd)


def _read_file_descriptor(file_fd: int) -> bytes:
    os.lseek(file_fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while chunk := os.read(file_fd, 8192):
        chunks.append(chunk)
    return b"".join(chunks)


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]], skill_name: str
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _unexpected_file(skill_name, key)
        result[key] = value
    return result


def _open_skill_metadata_file(metadata_fd: int, filename: str, skill_name: str) -> int:
    try:
        return _open_regular_file_at(
            metadata_fd,
            filename,
            skill_name,
            f"{SIGNING_DIR}/{filename}",
            allow_missing=True,
        )
    except FileNotFoundError:
        if filename == "Manifest.json":
            raise ErrManifestMissing(skill_name)
        raise ErrSigMissing(skill_name)


def verify_skill(skill_dir: str, trusted_keys: list) -> tuple[bool, str]:
    """Verify a single skill directory"""
    skill_name = os.path.basename(skill_dir)
    root_fd = _open_directory_path(skill_dir, skill_name)
    try:
        try:
            metadata_fd = _open_directory_at(
                root_fd, SIGNING_DIR, skill_name, SIGNING_DIR, allow_missing=True
            )
        except FileNotFoundError as error:
            raise ErrManifestMissing(skill_name) from error
        try:
            manifest_fd = _open_skill_metadata_file(
                metadata_fd, "Manifest.json", skill_name
            )
            try:
                signature_fd = _open_skill_metadata_file(
                    metadata_fd, ".skill.sig", skill_name
                )
            except Exception:
                os.close(manifest_fd)
                raise
        finally:
            os.close(metadata_fd)

        try:
            manifest_data = _read_file_descriptor(manifest_fd)
            signature_data = _read_file_descriptor(signature_fd)
        finally:
            os.close(manifest_fd)
            os.close(signature_fd)

        with tempfile.TemporaryDirectory() as verification_dir:
            manifest_path = os.path.join(verification_dir, "Manifest.json")
            sig_path = os.path.join(verification_dir, ".skill.sig")
            with open(manifest_path, "wb") as manifest_file:
                manifest_file.write(manifest_data)
            with open(sig_path, "wb") as signature_file:
                signature_file.write(signature_data)

            verify_signature(manifest_path, sig_path, trusted_keys, skill_name)

        try:
            manifest = json.loads(
                manifest_data,
                object_pairs_hook=lambda pairs: _reject_duplicate_json_keys(
                    pairs, skill_name
                ),
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise _unexpected_file(skill_name, "Manifest.json") from error

        _verify_manifest_hashes_fd(root_fd, manifest, skill_name)
    finally:
        os.close(root_fd)

    return True, skill_name


def verify_skills_dir(skills_dir: str, trusted_keys: list) -> SkillsDirectoryResult:
    """Verify all candidate skills in one best-effort search root.

    Missing roots are valid because packaged and raw installations use different
    locations. Existing roots that cannot be enumerated still raise an error.
    """
    root = Path(skills_dir)
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name)
    except FileNotFoundError:
        return {
            "checked": 0,
            "passed": [],
            "failed": [],
        }

    passed: list[str] = []
    failed: list[VerificationFailure] = []
    checked = 0

    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            mode = entry.stat().st_mode
        except FileNotFoundError:
            # A dangling symlink is not a usable skill directory; skip it like
            # any other non-directory entry instead of aborting the whole run.
            continue
        if not stat.S_ISDIR(mode):
            continue

        checked += 1
        try:
            _, skill_name = verify_skill(str(entry), trusted_keys)
            passed.append(skill_name)
        except Exception as e:
            failed.append({"name": entry.name, "error": str(e)})

    return {
        "checked": checked,
        "passed": passed,
        "failed": failed,
    }


def _verification_outcome(
    checked: int, failed: list[VerificationFailure]
) -> VerificationOutcome:
    """Return the semantic outcome for a completed verification run."""
    if failed:
        return "failed"
    if checked == 0:
        return "no_candidates"
    return "verified"


def run_verification(skill: str | None = None) -> VerificationResult:
    """Run verification and return structured results.

    Handles the full workflow: load trusted keys, verify single skill or
    all configured directories, and aggregate results.

    Args:
        skill: Optional path to a single skill directory.  When *None*,
               all directories listed in ``config.conf`` are scanned.

    Returns:
        Structured outcome, checked count, and per-skill results.
    """
    trusted_keys = load_trusted_keys(DEFAULT_TRUSTED_KEYS_DIR)

    if skill is not None:
        try:
            verify_skill(skill, trusted_keys)
            return {
                "outcome": "verified",
                "checked": 1,
                "passed": [os.path.basename(os.path.normpath(skill))],
                "failed": [],
            }
        except Exception as e:
            failed: list[VerificationFailure] = [
                {
                    "name": os.path.basename(os.path.normpath(skill)),
                    "error": str(e),
                }
            ]
            return {
                "outcome": "failed",
                "checked": 1,
                "passed": [],
                "failed": failed,
            }

    config = load_config(DEFAULT_CONFIG)
    all_passed: list[str] = []
    all_failed: list[VerificationFailure] = []
    checked = 0
    seen_roots: set[Path] = set()

    for skills_dir in config.get("skills_dirs", []):
        canonical_root = Path(skills_dir).resolve(strict=False)
        if canonical_root in seen_roots:
            continue
        seen_roots.add(canonical_root)

        results = verify_skills_dir(skills_dir, trusted_keys)
        checked += results["checked"]
        all_passed.extend(results["passed"])
        all_failed.extend(results["failed"])

    return {
        "outcome": _verification_outcome(checked, all_failed),
        "checked": checked,
        "passed": all_passed,
        "failed": all_failed,
    }


def format_verification_result(results: VerificationResult) -> str:
    """Render the canonical human-readable verification result."""
    output_lines: list[str] = []
    for name in results["passed"]:
        output_lines.append(f"[OK] {name}")
    for item in results["failed"]:
        output_lines.append(f"[ERROR] {item['name']}")
        output_lines.append(f"  {item['error']}")

    output_lines.append("")
    output_lines.append("=" * 50)
    output_lines.append(f"CHECKED: {results['checked']}")
    output_lines.append(f"PASSED: {len(results['passed'])}")
    output_lines.append(f"FAILED: {len(results['failed'])}")
    output_lines.append("=" * 50)

    status = {
        "verified": "VERIFICATION PASSED",
        "failed": "VERIFICATION FAILED",
        "no_candidates": "VERIFICATION SKIPPED: NO CANDIDATE SKILLS",
    }[results["outcome"]]
    output_lines.append(status)
    return "\n".join(output_lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify skill integrity and signatures"
    )
    parser.add_argument("--skill", "-s", help="Verify single skill directory")
    args = parser.parse_args()

    try:
        results = run_verification(args.skill)
        print(format_verification_result(results), end="")
        return 1 if results["outcome"] == "failed" else 0

    except Exception as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
