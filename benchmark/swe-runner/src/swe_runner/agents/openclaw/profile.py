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

"""Per-instance OpenClaw profile preparation for local runs."""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from unicodedata import normalize

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw.config import (
    resolve_openclaw_config_path,
    resolve_openclaw_config_path_from_env,
    resolve_openclaw_home_dir,
)
from swe_runner.agents.openclaw.identifiers import safe_session_component
from swe_runner.common.path_validation import is_windows_reserved_name, resolve_directory_path

logger = logging.getLogger(__name__)

_PROFILE_ROOT_DIRNAME = "openclaw-profiles"
_OWNER_FILE = ".swe-runner-instance-id"
_INSTALL_LOCK = threading.Lock()


@dataclass(frozen=True)
class OpenClawCaseProfile:
    """OpenClaw profile state for one SWE-bench instance."""

    name: str
    directory: Path
    config_path: Path
    link_path: Path


def validate_profile_instance_id(instance_id: str) -> None:
    if not isinstance(instance_id, str):
        raise ValueError(f"Invalid OpenClaw instance_id: {instance_id!r}")
    parts = instance_id.replace("\\", "/").split("/")
    if (
        not instance_id.isprintable()
        or not any(ch.isalnum() for ch in instance_id)
        or any(
            part in (".", "..") or part.endswith(" ") or is_windows_reserved_name(part)
            for part in parts
        )
    ):
        raise ValueError(f"Invalid OpenClaw instance_id: {instance_id!r}")
    posix_path = PurePosixPath(instance_id)
    windows_path = PureWindowsPath(instance_id)
    if (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.root)
        or instance_id.endswith(("/", "\\"))
    ):
        raise ValueError(f"Invalid OpenClaw instance_id: {instance_id!r}")


def _profile_candidates(root: Path, instance_id: str, *, owned: set[str] | None = None) -> Iterator[Path]:
    """Follow redo order, optionally restricted to known installations of this ID."""
    # Bound long IDs by bytes and keep space for the digest and retry counter.
    slug = safe_session_component(instance_id)
    encoded = slug.encode("utf-8")
    stem = encoded[:220].decode("utf-8", errors="ignore")
    if len(encoded) > 255:
        slug = stem
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]
    fallback = f"{stem}--{digest}"
    names = owned if owned is not None else {entry.name for entry in root.iterdir()}
    occupied = {name.casefold() for name in names}

    # A redo must find its previous allocation even if a lower slot was vacated.
    prefix = f"{fallback}-"
    retries = (
        n
        for n in names
        if n.startswith(prefix) and (suffix := n[len(prefix) :]).isascii() and suffix.isdigit()
    )
    if fallback in names:
        yield root / fallback
    for name in sorted(retries, key=lambda n: int(n[len(prefix) :])):
        yield root / name
    if slug in names or (owned is None and slug.casefold() not in occupied):
        yield root / slug
    if owned is not None:
        return
    for index in itertools.count():
        name = fallback if not index else f"{fallback}-{index}"
        if name.casefold() not in occupied:
            yield root / name


def _owned_by(directory: Path, instance_id: str) -> bool:
    # Missing or unreadable markers (including legacy profiles) prove nothing.
    marker = directory / _OWNER_FILE
    expected = instance_id.encode("utf-8")
    try:
        if marker.is_symlink() or not marker.is_file():
            return False
        with marker.open("rb") as stream:
            return stream.read(len(expected) + 1) == expected
    except OSError:
        return False


def redo_profile_dirs(root: Path, instances: list[str]) -> dict[str, Path]:
    """Locate only installations needed to recover missing redo paths."""
    try:
        installed = {normalize("NFC", path.name): path for path in root.iterdir()}
    except FileNotFoundError:
        installed = {}
    names = set(installed)
    result: dict[str, Path] = {}
    for owner in instances:
        # Use the manager's finite lookup order, including numbered retries.
        # A lower slot may have become free since the original installation.
        for candidate in _profile_candidates(root, owner, owned=names):
            path = installed[candidate.name]
            if not path.is_symlink() and not path.is_junction() and _owned_by(path, owner):
                result[owner] = path
                break
        else:
            # Legacy layouts used the plain slug without an owner marker.
            slug = safe_session_component(owner)
            legacy = installed.get(slug, root / slug)
            if not (legacy / _OWNER_FILE).exists(follow_symlinks=False):
                result[owner] = legacy
    return result


def conflicts_with_profile_inputs(root: Path, destination: Path) -> bool:
    """Check a resolved output before creating either the file or its parents."""
    # A new visible subdirectory would be treated as another profile on the next scan.
    directory = root.resolve()
    if destination.is_relative_to(directory):
        parts = destination.relative_to(directory).parts
        if len(parts) > 1 and not parts[0].startswith(".") and not (directory / parts[0]).exists():
            return True

    exists = destination.exists()

    def conflicts(path: Path) -> bool:
        if path.is_symlink():
            return False  # The reader ignores linked metadata and markers.
        if exists:
            return path.is_file() and destination.samefile(path)
        # Creating a previously absent marker, even as a directory, hides a legacy profile.
        return destination.is_relative_to(path.resolve())

    return conflicts(root.parent / "run_metadata.json") or any(
        conflicts(profile / _OWNER_FILE)
        for profile in root.iterdir()
        if not profile.name.startswith(".") and profile.is_dir()
    )


def _recorded_profile_names(root: Path) -> dict[str, set[str]]:
    """Use run metadata only to disambiguate directories under this root."""
    metadata = root.parent / "run_metadata.json"
    if metadata.is_symlink() or not metadata.is_file():
        return {}
    try:
        # Preserve repeated owner and mapping keys until we know which
        # directories still exist. JSON arrays remain lists.
        payload = json.loads(metadata.read_text(encoding="utf-8-sig"), object_pairs_hook=tuple)
    except (OSError, ValueError):
        logger.warning("Cannot read profile mappings from %s", metadata)
        return {}
    if not isinstance(payload, tuple):
        return {}
    resolved = root.resolve()
    names: dict[str, set[str]] = {}
    for key, paths in payload:
        if key != "openclaw_profile_dirs" or not isinstance(paths, tuple):
            continue
        for owner, path in paths:
            if isinstance(path, str) and Path(path).parent == resolved:
                with contextlib.suppress(ValueError):
                    validate_profile_instance_id(owner)
                    names.setdefault(owner, set()).add(normalize("NFC", Path(path).name))
    return names


def active_profile_dirs(root: Path) -> dict[str, Path]:
    """Select one installed profile per owner before opening any transcript stores."""
    legacy: dict[str, Path] = {}
    marked: dict[str, list[Path]] = {}
    for path in sorted(root.iterdir()):
        if path.name.startswith(".") or not path.is_dir():
            continue
        marker = path / _OWNER_FILE
        # An alias is not a second installation. Keep it subject to the
        # existing duplicate-store check rather than claiming its target's ID.
        if path.is_symlink() or path.is_junction() or not marker.exists(follow_symlinks=False):
            legacy[path.name] = path
            continue
        try:
            if marker.is_symlink() or not marker.is_file():
                raise ValueError("expected a regular file")
            owner = marker.read_text(encoding="utf-8")
            validate_profile_instance_id(owner)
        except ValueError:
            logger.warning("Skipping profile with invalid owner marker: %s", marker)
            continue
        marked.setdefault(owner, []).append(path)

    if not marked:
        return legacy
    active = {owner: paths[0] for owner, paths in marked.items() if len(paths) == 1}
    if not legacy and len(active) == len(marked):
        return active
    recorded = _recorded_profile_names(root)
    for owner, paths in marked.items():
        if owner in active:
            continue
        # Prefer a recorded installation. Otherwise follow the same allocation
        # order as a redo, even if an older directory was touched more recently.
        installed = {normalize("NFC", p.name): p for p in paths}
        matches = recorded.get(owner, set()) & installed.keys()
        if len(matches) > 1:
            raise ValueError(f"ambiguous recorded OpenClaw profiles for {owner!r} in run_metadata.json")
        current = installed[next(iter(matches))] if matches else None
        if current is None:
            candidates = _profile_candidates(root, owner, owned=set(installed))
            current = next((installed[p.name] for p in candidates), None)
        if current is None:
            raise ValueError(f"ambiguous OpenClaw profiles for {owner!r}")
        active[owner] = current

    # A legacy slug may belong to a different, recorded instance. Absent
    # such evidence a marked replacement supersedes its old unmarked slug.
    # Some filesystems return decomposed names. Never normalize the raw ID.
    replaced = {normalize("NFC", safe_session_component(owner)) for owner in marked}
    distinct: dict[str, set[str]] = {}
    for owner, names in recorded.items():
        slug = normalize("NFC", safe_session_component(owner))
        if owner not in marked and slug in names:
            distinct.setdefault(slug, set()).add(owner)
    for name, path in legacy.items():
        key = normalize("NFC", name)
        if key not in replaced:
            active.setdefault(name, path)
        elif owners := distinct.get(key):
            if len(owners) > 1:
                raise ValueError(f"ambiguous owners for legacy OpenClaw profile {name!r} in run_metadata.json")
            active[next(iter(owners))] = path
    return active


def _resolve_profile_path(value: Path | str, label: str) -> Path:
    """Validate and expand a profile-manager directory path without misresolving home or './~/...'."""
    try:
        return resolve_directory_path(value, label=f"OpenClaw {label}")
    except ValueError as exc:
        raise AgentEnvironmentError(f"Invalid OpenClaw {label}: {exc}") from exc


def _resolve_default_profile_link_root() -> Path:
    try:
        return resolve_openclaw_home_dir()
    except RuntimeError as exc:
        raise AgentEnvironmentError(str(exc)) from exc


class OpenClawCaseProfileManager:
    """Create a run-local OpenClaw profile and expose it via OpenClaw's profile path."""

    def __init__(
        self,
        *,
        output_dir: Path | str,
        base_config_path: Path | str | None = None,
        profile_link_root: Path | str | None = None,
    ) -> None:
        self._output_dir = _resolve_profile_path(output_dir, "output directory").resolve()
        self._base_config_path = base_config_path
        self._profile_link_root = (
            _resolve_profile_path(profile_link_root, "profile link root")
            if profile_link_root is not None
            else _resolve_default_profile_link_root()
        )

    def resolve_base_config_path(self) -> Path:
        """Resolve and validate the host base OpenClaw config path."""
        path, _ = self._base_config_source()
        return path

    def prepare(
        self,
        instance_id: str,
        *,
        prepare_staged: Callable[[Path], None] | None = None,
    ) -> OpenClawCaseProfile:
        validate_profile_instance_id(instance_id)
        profile = self._install_profile(instance_id, prepare_staged=prepare_staged)
        logger.info(
            "OPENCLAW_PROFILE_READY instance=%s profile=%s dir=%s link=%s",
            instance_id,
            profile.name,
            profile.directory,
            profile.link_path,
        )
        return profile

    def _claim_profile(self, root: Path, instance_id: str) -> tuple[OpenClawCaseProfile, bool, os.stat_result | None]:
        if root.is_symlink() or root.is_junction() or (root.exists() and not root.is_dir()):
            raise AgentEnvironmentError(f"Invalid OpenClaw profile root: {root}")
        root.mkdir(exist_ok=True)
        prefix = safe_session_component(instance_id)[:48]
        for directory in _profile_candidates(root, instance_id):
            digest = hashlib.sha256(str(directory).encode("utf-8")).hexdigest()[:8]
            name = f"swebench-{prefix}-{digest}"
            profile = OpenClawCaseProfile(
                name=name,
                directory=directory,
                config_path=directory / "openclaw.json",
                link_path=self._profile_link_root / f".openclaw-{name}",
            )
            existing = None
            with contextlib.suppress(FileNotFoundError):
                existing = directory.lstat()
            # An occupied CLI path cannot belong to a yet-to-be-created profile.
            if existing is None and profile.link_path.exists(follow_symlinks=False):
                continue
            created = self._ensure_profile_link(profile, instance_id)
            if created is not None:
                return profile, created, existing
        raise AgentEnvironmentError(f"Cannot allocate OpenClaw profile for {instance_id}")

    def cleanup_link(self, profile: OpenClawCaseProfile) -> None:
        link_path = profile.link_path
        if not link_path.is_symlink():
            return
        if link_path.resolve(strict=False) != profile.directory.resolve(strict=False):
            return
        link_path.unlink()
        logger.info("OPENCLAW_PROFILE_LINK_REMOVED profile=%s link=%s", profile.name, link_path)

    def _install_profile(
        self,
        instance_id: str,
        *,
        prepare_staged: Callable[[Path], None] | None = None,
    ) -> OpenClawCaseProfile:
        root = self._output_dir / _PROFILE_ROOT_DIRNAME
        self._output_dir.mkdir(parents=True, exist_ok=True)
        # Keep transients outside openclaw-profiles, which is enumerated by
        # trace and usage readers. All renames stay on the output filesystem.
        scratch = Path(tempfile.mkdtemp(prefix=".profile-", dir=self._output_dir))
        staged = scratch / "new"
        previous = scratch / "previous"
        created_link = False
        keep_backup = False
        try:
            staged.mkdir()
            self._copy_base_config(staged / "openclaw.json")
            if prepare_staged is not None:
                prepare_staged(staged)
            with (staged / _OWNER_FILE).open("xb") as marker:
                marker.write(instance_id.encode("utf-8"))
            # Parallel cases stage independently. Serialize the ownership check
            # and swap so another worker never claims the gap during a redo.
            with _INSTALL_LOCK:
                profile, created_link, existing = self._claim_profile(root, instance_id)
                profile_dir = profile.directory
                try:
                    if existing is not None:
                        profile_dir.rename(previous)
                        if not os.path.samestat(existing, previous.lstat()):
                            raise AgentEnvironmentError(f"OpenClaw profile changed during install: {profile_dir}")
                    staged.rename(profile_dir)
                except BaseException:
                    # Never discard the old transcript if rollback is blocked.
                    keep_backup = previous.exists(follow_symlinks=False)
                    if keep_backup and not profile_dir.exists(follow_symlinks=False):
                        try:
                            previous.rename(profile_dir)
                        except BaseException:
                            with contextlib.suppress(BaseException):
                                logger.exception(
                                    "Could not restore previous OpenClaw profile %s from %s",
                                    profile_dir,
                                    previous,
                                )
                        else:
                            keep_backup = False
                    raise
            return profile
        except BaseException:
            if created_link:
                with contextlib.suppress(OSError):
                    self.cleanup_link(profile)
            raise
        finally:
            if keep_backup:
                with contextlib.suppress(BaseException):
                    logger.error("Could not restore previous OpenClaw profile; recover it from %s", previous)
            else:
                try:
                    shutil.rmtree(scratch)
                except OSError:
                    with contextlib.suppress(BaseException):
                        logger.warning("Could not remove OpenClaw staging directory %s", scratch, exc_info=True)

    def _base_config_source(self) -> tuple[Path, bool]:
        """Check the source before workspace reset and again when staging the profile."""
        path = resolve_openclaw_config_path(self._base_config_path)
        try:
            mode = path.stat().st_mode
        except FileNotFoundError as exc:
            if path.is_symlink():
                raise AgentEnvironmentError(f"OpenClaw base config is a broken symlink: {path}") from exc
            # Only an absent default may use {}. Explicit configs carry the
            # provider and plugin wiring requested for this run.
            if self._base_config_path is not None or resolve_openclaw_config_path_from_env() is not None:
                raise AgentEnvironmentError(f"OpenClaw base config not found: {path}") from exc
            return path, False
        except OSError as exc:
            raise AgentEnvironmentError(f"Cannot inspect OpenClaw base config {path}: {exc}") from exc

        if not stat.S_ISREG(mode):
            raise AgentEnvironmentError(f"OpenClaw base config is not a file: {path}")
        return path, True

    def _copy_base_config(self, target_config_path: Path) -> None:
        try:
            source_config_path, available = self._base_config_source()
        except RuntimeError as exc:
            # Resolution can reject a broken link before the file checks below.
            raise AgentEnvironmentError(str(exc)) from exc
        if available:
            shutil.copy2(source_config_path, target_config_path)
            return

        target_config_path.write_text(json.dumps({}, indent=2), encoding="utf-8")
        logger.warning("OPENCLAW_BASE_CONFIG_MISSING path=%s using_empty_config=true", source_config_path)

    def _ensure_profile_link(self, profile: OpenClawCaseProfile, instance_id: str) -> bool | None:
        """Only expose a free or owned target. Return None to try the next candidate."""
        profile_dir, link_path = profile.directory, profile.link_path
        if profile_dir.is_symlink() or profile_dir.is_junction():
            return None
        if profile_dir.exists() and (not profile_dir.is_dir() or not _owned_by(profile_dir, instance_id)):
            return None
        link_path.parent.mkdir(parents=True, exist_ok=True)
        if link_path.is_symlink():
            if link_path.resolve(strict=False) == profile_dir.resolve(strict=False):
                return False
            raise AgentEnvironmentError(f"OpenClaw profile link already exists for another target: {link_path}")
        if link_path.exists():
            raise AgentEnvironmentError(f"OpenClaw profile path already exists and is not a symlink: {link_path}")
        link_path.symlink_to(profile_dir, target_is_directory=True)
        return True
