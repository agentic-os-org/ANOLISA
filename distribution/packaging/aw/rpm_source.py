"""Stage reproducible AW RPM source and vendor archives from an immutable commit."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Sequence
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from typing import BinaryIO

from common import Cancellation, digest, run
import sdk_candidate

DEFAULT_REPOSITORY_URL = "https://github.com/agentic-os-org/ANOLISA"
DEFAULT_PACKAGE_NAME = "aw"
DEFAULT_TAG_PREFIX = "aw/v"
DEFAULT_LEGAL_FILES = ("LICENSE", "NOTICE")
DEFAULT_SPEC_RELPATH = "src/aw/packaging/rpm/aw.spec.in"
DEFAULT_BUNDLED_PROVIDERS = ("providers/agent-sec-core", "providers/tokenless")
PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]*$")
RPM_VERSION_RE = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:[~+^][0-9A-Za-z._~+^]+)?$"
)
SAFE_RELPATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
TOOLCHAIN_CHANNEL_RE = re.compile(r'^\s*channel\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
UNEXPANDED_TOKEN_RE = re.compile(r"@[A-Z][A-Z0-9_]*@")
TOML_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*$")
TOML_KEY_RE = re.compile(r'^([A-Za-z0-9_-]+)\s*=\s*"([^"]+)"\s*$')

SdkBuilder = Callable[[Path, str, Path, str, Cancellation], dict]


def validate_package_name(name: str) -> str:
    """Reject package names that could alter archive paths or spec headers."""
    if not PACKAGE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid RPM package name: {name!r}")
    return name


def validate_rpm_version(version: str) -> str:
    """Accept RPM-compatible SemVer and tilde pre-releases; forbid hyphens."""
    if "-" in version:
        suggested = version.replace("-", "~", 1)
        raise ValueError(
            f"invalid RPM version {version!r}: hyphens are forbidden in RPM Version "
            f"headers; use '~' for pre-releases (for example {suggested!r})"
        )
    if not RPM_VERSION_RE.fullmatch(version) or ".." in version or version[-1] in ".~+^":
        raise ValueError(f"invalid RPM version: {version!r}")
    return version


def validate_relpath(path: str) -> str:
    """Ensure archived paths stay normalized and relative to the repository root."""
    normalized = path.strip().strip("/")
    if (
        not normalized
        or not SAFE_RELPATH_RE.fullmatch(normalized)
        or any(part in {".", ".."} for part in normalized.split("/"))
    ):
        raise ValueError(f"invalid repository-relative path: {path!r}")
    return normalized


def discover_legal_files(explicit: Sequence[str] | None = None) -> tuple[str, ...]:
    """Return top-level legal files to embed in Source0 and RPM doc directories."""
    selected = tuple(validate_relpath(item) for item in (explicit or DEFAULT_LEGAL_FILES))
    if not selected or len(selected) != len(set(selected)):
        raise ValueError("legal files must be a nonempty unique list")
    return selected


def _toml_section_field(manifest: Path, section_name: str, field: str) -> str:
    in_section = False
    for raw in manifest.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if (sec := TOML_SECTION_RE.match(stripped)) is not None:
            in_section = sec.group(1).strip() == section_name
            continue
        if in_section and (kv := TOML_KEY_RE.match(stripped)) and kv.group(1) == field:
            return kv.group(2)
    raise ValueError(f"missing [{section_name}].{field} in {manifest}")


def _extract_module_constant(source_text: str, constant_name: str) -> object | None:
    """Safely evaluate a top-level literal assignment from archived Python source."""
    for node in ast.parse(source_text).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == constant_name:
                    return ast.literal_eval(node.value)
    return None


def _git_has_path(repo: Path, commit: str, relpath: str, cancel: Cancellation) -> bool:
    out = run(["git", "ls-tree", "--name-only", commit, "--", relpath], repo, cancel, 30)
    return relpath in out.decode("utf-8").splitlines()


def _git_read_text(repo: Path, commit: str, relpath: str, cancel: Cancellation) -> str:
    return run(["git", "show", f"{commit}:{relpath}"], repo, cancel, 30).decode("utf-8")


def resolve_candidate_components(
    repo: Path, commit: str, explicit: Sequence[str] | None, cancel: Cancellation
) -> tuple[str, ...]:
    """Resolve AW and bundled Provider workspaces strictly from the candidate commit."""
    if explicit:
        selected = tuple(validate_relpath(item) for item in explicit)
        if len(selected) != len(set(selected)):
            raise ValueError("component workspaces must be unique")
    else:
        bundled = DEFAULT_BUNDLED_PROVIDERS
        relver_path = "distribution/packaging/aw/release_version.py"
        if _git_has_path(repo, commit, relver_path, cancel):
            parsed = _extract_module_constant(
                _git_read_text(repo, commit, relver_path, cancel), "BUNDLED_PROVIDER_DIRS"
            )
            if isinstance(parsed, (tuple, list)) and all(isinstance(x, str) for x in parsed):
                bundled = tuple(validate_relpath(x) for x in parsed)
        selected = ("src/aw", *bundled)
    for component in selected:
        if not _git_has_path(repo, commit, f"{component}/Cargo.toml", cancel):
            raise ValueError(f"commit {commit} is missing {component}/Cargo.toml")
    return selected


def resolve_candidate_sdk_packages(
    repo: Path, commit: str, cancel: Cancellation
) -> tuple[tuple[str, str, str], ...]:
    """Read SDK_PACKAGES declared in the candidate commit when available."""
    sdk_rel = "distribution/packaging/aw/sdk_candidate.py"
    if _git_has_path(repo, commit, sdk_rel, cancel):
        parsed = _extract_module_constant(
            _git_read_text(repo, commit, sdk_rel, cancel), "SDK_PACKAGES"
        )
        if isinstance(parsed, (tuple, list)):
            return tuple((str(a), str(b), str(c)) for a, b, c in parsed)
    return sdk_candidate.SDK_PACKAGES


def resolve_version_from_tree(
    extracted_root: Path,
    components: Sequence[str],
    sdk_packages: Sequence[tuple[str, str, str]],
    requested: str | None,
) -> str:
    """Verify the archived release version before applying any RPM version override."""
    crate_manifests = sorted((extracted_root / "src/aw/crates").glob("*/Cargo.toml"))
    if not crate_manifests:
        raise ValueError("archived candidate is missing src/aw/crates/*/Cargo.toml")
    provider_manifests = [extracted_root / comp / "Cargo.toml" for comp in components[1:]]
    versions = {
        m.relative_to(extracted_root).as_posix(): _toml_section_field(m, "package", "version")
        for m in [*crate_manifests, *provider_manifests]
    }
    for component in components[1:]:
        manifest = f"{component}/capabilities.json"
        versions[manifest] = json.loads((extracted_root / manifest).read_text("utf-8"))["version"]
    for kind, _, directory in sdk_packages:
        manifest = extracted_root / directory / (
            "package.json" if kind == "npm" else "pyproject.toml"
        )
        if not manifest.is_file():
            raise ValueError(f"archived candidate is missing SDK manifest {directory}")
        if kind == "npm":
            versions[directory] = str(json.loads(manifest.read_text("utf-8"))["version"])
        else:
            versions[directory] = _toml_section_field(manifest, "project", "version")
    primary = versions.get("src/aw/crates/aw-cli/Cargo.toml")
    if not primary or any(value != primary for value in versions.values()):
        raise ValueError(f"inconsistent AW release versions in candidate: {versions}")
    return validate_rpm_version(requested or primary)


def resolve_release_tag(
    repo: Path,
    commit: str,
    version: str,
    tag_prefix: str,
    require_tag: bool,
    cancel: Cancellation,
) -> str | None:
    """Return the release tag when it points at commit, or None on untagged builds."""
    if not tag_prefix:
        if require_tag:
            raise ValueError("--require-tag needs a non-empty --tag-prefix")
        return None
    expected = f"{tag_prefix}{version}"
    tags = set(run(["git", "tag", "--points-at", commit], repo, cancel, 30).decode().splitlines())
    if expected in tags:
        return expected
    if require_tag:
        raise ValueError(f"commit {commit} does not match required release tag {expected}")
    return None


def read_toolchain(stage_pkg: Path, components: Sequence[str]) -> str:
    """Read and cross-check rust-toolchain.toml across all staged workspaces."""
    ref_path = stage_pkg / components[0] / "rust-toolchain.toml"
    if not ref_path.is_file():
        raise ValueError(f"missing rust-toolchain.toml in {components[0]}")
    ref_bytes = ref_path.read_bytes()
    match = TOOLCHAIN_CHANNEL_RE.search(ref_bytes.decode("utf-8"))
    if match is None:
        raise ValueError(f"missing toolchain channel in {components[0]}/rust-toolchain.toml")
    for component in components[1:]:
        cand_path = stage_pkg / component / "rust-toolchain.toml"
        if not cand_path.is_file():
            raise ValueError(f"missing rust-toolchain.toml in {component}")
        if cand_path.read_bytes() != ref_bytes:
            raise ValueError(f"rust-toolchain.toml mismatch between {components[0]} and {component}")
    return match.group(1)


def select_cargo_command(cargo: str, toolchain: str) -> list[str]:
    """Prefer rustup's +<channel> selector when supported; fall back to plain cargo."""
    try:
        probe = subprocess.run(
            [cargo, f"+{toolchain}", "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        if probe.returncode == 0:
            return [cargo, f"+{toolchain}"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return [cargo]


def normalize_vendor_config(raw_config: str, stage_root: Path, stage_pkg: Path) -> str:
    """Rewrite cargo vendor output to portable relative paths with offline enforcement."""
    text = raw_config
    for candidate in (
        (stage_pkg / "vendor").resolve().as_posix(),
        (stage_pkg / "vendor").as_posix(),
        str((stage_pkg / "vendor").resolve()),
        str(stage_pkg / "vendor"),
    ):
        text = text.replace(candidate, "vendor")
    if not text.strip():
        text = (
            '[source.crates-io]\nreplace-with = "vendored-sources"\n\n'
            '[source.vendored-sources]\ndirectory = "vendor"\n'
        )
    text = text.rstrip() + "\n\n[net]\noffline = true\n"
    for forbidden in {str(stage_root), str(stage_root.resolve()), stage_root.as_posix()}:
        if forbidden and forbidden in text:
            raise ValueError("build-host staging path leaked into .cargo/config.toml")
    if 'directory = "vendor"' not in text:
        raise ValueError("vendored Cargo config is missing relative vendor directory")
    return text


class _CancelWriter:
    """Keep gzip compression interruptible on large vendor archives."""

    def __init__(self, stream: BinaryIO, cancel: Cancellation) -> None:
        self.stream, self.cancel = stream, cancel

    def write(self, data: bytes) -> int:
        self.cancel.check()
        return self.stream.write(data)

    def flush(self) -> None:
        self.stream.flush()


def _iter_tree(root: Path, arc_prefix: str) -> list[tuple[Path, str]]:
    if root.is_symlink():
        raise ValueError(f"refusing to archive symlink: {root}")
    entries = [(root, arc_prefix)]
    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            entries.extend(_iter_tree(child, f"{arc_prefix}/{child.name}"))
    return entries


def write_reproducible_tar_gz(
    roots: Sequence[tuple[Path, str]], destination: Path, epoch: int, cancel: Cancellation
) -> None:
    """Create a deterministic PAX .tar.gz archive normalized to commit timestamp."""
    with destination.open("xb") as raw_out:
        with gzip.GzipFile(
            filename="", fileobj=_CancelWriter(raw_out, cancel), mode="wb", mtime=0
        ) as gz_out:
            with tarfile.open(fileobj=gz_out, mode="w|", format=tarfile.PAX_FORMAT) as archive:
                for root, prefix in roots:
                    for fs_path, arcname in _iter_tree(root, prefix):
                        cancel.check()
                        st = fs_path.lstat()
                        info = tarfile.TarInfo(arcname)
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        info.mtime = epoch
                        if fs_path.is_dir():
                            info.type, info.mode, info.size = tarfile.DIRTYPE, 0o755, 0
                            archive.addfile(info)
                        elif fs_path.is_file():
                            info.type = tarfile.REGTYPE
                            info.mode = 0o755 if (st.st_mode & 0o111) else 0o644
                            info.size = st.st_size
                            with fs_path.open("rb") as handle:
                                archive.addfile(info, handle)
                        else:
                            raise ValueError(f"unsupported archive member: {fs_path}")
    cancel.check()


def validate_spec_components(
    spec_text: str, package_name: str, components: Sequence[str], stage_pkg: Path
) -> None:
    """Validate staged Provider Cargo manifests against the RPM spec contract."""
    if not components or components[0] != "src/aw":
        raise ValueError("first staged component must be 'src/aw'")
    staged_entries: list[tuple[str, str]] = []
    prefix = f"{package_name}-provider-"
    for comp in components[1:]:
        if not comp.startswith("providers/") or "/" in comp.removeprefix("providers/"):
            raise ValueError(f"Provider workspace must be a direct child of providers/: {comp}")
        dir_name = comp.removeprefix("providers/")
        pkg = _toml_section_field(stage_pkg / comp / "Cargo.toml", "package", "name")
        if not pkg.startswith(prefix) or not pkg.removeprefix(prefix):
            raise ValueError(f"Provider package {pkg!r} in {comp} must start with {prefix!r}")
        staged_entries.append((dir_name, pkg.removeprefix(prefix)))
    sdk_candidate.check_spec_provider_bijection(spec_text, package_name, staged_entries)


def render_spec_text(spec_text: str, label: str, output_path: Path, version: str) -> Path:
    """Render @VERSION@ in an RPM spec template and reject unexpanded tokens."""
    validate_rpm_version(version)
    if "@VERSION@" not in spec_text:
        raise ValueError(f"spec template is missing @VERSION@ placeholder: {label}")
    rendered = spec_text.replace("@VERSION@", version)
    if leftover := UNEXPANDED_TOKEN_RE.findall(rendered):
        raise ValueError(f"unexpanded placeholders in {label}: {sorted(set(leftover))}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=output_path.parent, delete=False
    ) as handle:
        tmp_path = Path(handle.name)
        try:
            handle.write(rendered)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    os.replace(tmp_path, output_path)
    return output_path


def render_spec_template(template_path: Path, output_path: Path, version: str) -> Path:
    """Render an on-disk spec template file to output_path."""
    return render_spec_text(
        template_path.read_text(encoding="utf-8"), str(template_path), output_path, version
    )


def _atomic_install(source: Path, destination: Path, overwrite: bool) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite and destination.exists():
        raise ValueError(f"refusing to overwrite existing artifact: {destination}")
    with tempfile.NamedTemporaryFile(
        "wb", dir=destination.parent, prefix=f".{destination.name}.", delete=False
    ) as handle:
        tmp_path = Path(handle.name)
        try:
            with source.open("rb") as incoming:
                while chunk := incoming.read(1024 * 1024):
                    handle.write(chunk)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    tmp_path.chmod(0o644)
    os.replace(tmp_path, destination)
    return destination


def _resolve_spec_and_package_name(
    repo: Path,
    commit: str,
    package_name: str | None,
    spec_template: Path | None,
    spec_output: Path | None,
    spec_dir: Path | None,
    cancel: Cancellation,
) -> tuple[str, str | None, str]:
    """Resolve package name and spec text strictly from --spec-template or candidate."""
    if spec_output is not None and spec_dir is not None:
        raise ValueError("pass at most one of --spec-output and --spec-dir")
    if spec_template is not None and spec_output is None and spec_dir is None:
        raise ValueError("--spec-output or --spec-dir is required when --spec-template is set")
    if package_name is not None:
        validate_package_name(package_name)

    has_cand_spec = _git_has_path(repo, commit, DEFAULT_SPEC_RELPATH, cancel)
    spec_text: str | None = None
    spec_label = ""
    if spec_template is not None:
        resolved_tpl = spec_template.resolve()
        spec_text, spec_label = resolved_tpl.read_text("utf-8"), str(resolved_tpl)
    elif spec_output is not None or spec_dir is not None:
        if not has_cand_spec:
            raise ValueError(
                f"commit {commit} does not contain {DEFAULT_SPEC_RELPATH}; "
                "pass --spec-template explicitly"
            )
        spec_text = _git_read_text(repo, commit, DEFAULT_SPEC_RELPATH, cancel)
        spec_label = f"{commit}:{DEFAULT_SPEC_RELPATH}"

    if spec_text is not None:
        spec_base = validate_package_name(sdk_candidate.parse_spec_base_name(spec_text))
        if package_name is not None and package_name != spec_base:
            raise ValueError(
                f"requested package name {package_name!r} does not match spec Name {spec_base!r}"
            )
        return spec_base, spec_text, spec_label
    if package_name is not None:
        return package_name, None, ""
    if has_cand_spec:
        cand_spec = _git_read_text(repo, commit, DEFAULT_SPEC_RELPATH, cancel)
        return validate_package_name(sdk_candidate.parse_spec_base_name(cand_spec)), None, ""
    return DEFAULT_PACKAGE_NAME, None, ""


def stage_rpm_inputs(
    repo: Path,
    sources_dir: Path,
    *,
    version: str | None = None,
    candidate: str | None = None,
    package_name: str | None = None,
    repository_url: str = DEFAULT_REPOSITORY_URL,
    tag_prefix: str = DEFAULT_TAG_PREFIX,
    require_tag: bool = False,
    allow_dirty: bool = False,
    components: Sequence[str] | None = None,
    legal_files: Sequence[str] | None = None,
    spec_template: Path | None = None,
    spec_output: Path | None = None,
    spec_dir: Path | None = None,
    python: str = sys.executable,
    cargo: str = "cargo",
    overwrite: bool = False,
    write_checksums: bool = False,
    sdk_builder: SdkBuilder = sdk_candidate.build,
    cancel: Cancellation | None = None,
) -> dict[str, object]:
    """Stage deterministic Source0/Source1 archives and optional spec from one commit."""
    active_cancel = cancel or Cancellation()
    repo, sources_dir = repo.resolve(), sources_dir.resolve()
    selected_legal = discover_legal_files(legal_files)
    if candidate:
        commit = sdk_candidate.commit_id(repo, candidate, active_cancel)
    else:
        head = run(["git", "rev-parse", "--verify", "HEAD^{commit}"], repo, active_cancel, 30)
        commit = sdk_candidate.commit_id(repo, head.decode("utf-8").strip(), active_cancel)

    resolved_pkg_name, spec_text, spec_label = _resolve_spec_and_package_name(
        repo, commit, package_name, spec_template, spec_output, spec_dir, active_cancel
    )
    selected_components = resolve_candidate_components(repo, commit, components, active_cancel)
    archived_paths = [*selected_legal, *selected_components]

    if not candidate and not allow_dirty:
        watch = list(dict.fromkeys([*archived_paths, "distribution/packaging/aw"]))
        status = run(
            ["git", "status", "--porcelain", "--untracked-files=normal", "--", *watch],
            repo,
            active_cancel,
            30,
        ).decode("utf-8")
        if status.strip():
            raise ValueError(
                "uncommitted changes in AW packaging inputs; commit changes or pass --candidate"
            )

    epoch = int(run(["git", "show", "-s", "--format=%ct", commit], repo, active_cancel, 30).decode().strip())

    with tempfile.TemporaryDirectory(prefix="aw-rpm-source-") as temporary:
        stage = Path(temporary).resolve()
        raw_pkg = stage / "raw-source"
        raw_pkg.mkdir()

        git_tar = stage / "git-source.tar"
        run(
            ["git", "archive", "--format=tar", "--output", str(git_tar), commit, *archived_paths],
            repo,
            active_cancel,
            120,
        )
        run(["tar", "-xf", str(git_tar), "-C", str(raw_pkg)], stage, active_cancel, 120)
        git_tar.unlink()

        for required in selected_legal:
            if not (raw_pkg / required).is_file():
                raise ValueError(f"commit {commit} is missing legal file {required}")

        cand_sdks = resolve_candidate_sdk_packages(repo, commit, active_cancel)
        resolved_version = resolve_version_from_tree(raw_pkg, selected_components, cand_sdks, version)
        tag = resolve_release_tag(repo, commit, resolved_version, tag_prefix, require_tag, active_cancel)

        archive_prefix = f"{resolved_pkg_name}-{resolved_version}"
        stage_pkg = stage / archive_prefix
        raw_pkg.rename(stage_pkg)

        if spec_text is not None:
            validate_spec_components(spec_text, resolved_pkg_name, selected_components, stage_pkg)

        toolchain = read_toolchain(stage_pkg, selected_components)

        cand_meta = stage / "candidate-packaging"
        has_cand_sdk = _git_has_path(
            repo, commit, "distribution/packaging/aw/sdk_candidate.py", active_cancel
        )
        if sdk_builder is sdk_candidate.build and has_cand_sdk:
            cand_meta.mkdir()
            meta_tar = stage / "meta.tar"
            run(
                ["git", "archive", "--format=tar", "--output", str(meta_tar), commit, "distribution/packaging/aw"],
                repo,
                active_cancel,
                60,
            )
            run(["tar", "-xf", str(meta_tar), "-C", str(cand_meta)], stage, active_cancel, 60)
            meta_tar.unlink()

        previous_epoch = os.environ.get("SOURCE_DATE_EPOCH")
        os.environ["SOURCE_DATE_EPOCH"] = str(epoch)
        try:
            if sdk_builder is sdk_candidate.build and has_cand_sdk:
                sdk_script = str(cand_meta / "distribution/packaging/aw/sdk_candidate.py")
                sdk_cmd = [
                    sys.executable, "-B", sdk_script, "build", "--repo", str(repo),
                    "--candidate", commit, "--output", str(stage_pkg / "sdk"), "--python", python,
                ]
                run(sdk_cmd, stage, active_cancel, 600)
            else:
                sdk_builder(repo, commit, stage_pkg / "sdk", python, active_cancel)
        finally:
            if previous_epoch is None:
                os.environ.pop("SOURCE_DATE_EPOCH", None)
            else:
                os.environ["SOURCE_DATE_EPOCH"] = previous_epoch

        receipt_path = stage_pkg / "sdk/sdk-candidate.json"
        if not receipt_path.is_file():
            raise ValueError("SDK builder did not emit sdk/sdk-candidate.json")
        if tag is not None:
            receipt_data = json.loads(receipt_path.read_text("utf-8"))
            receipt_data["tag"] = tag
            receipt_path.write_text(json.dumps(receipt_data, indent=2) + "\n", "utf-8")

        source_record: dict[str, object] = {"repository": repository_url, "commit": commit}
        if tag is not None:
            source_record["tag"] = tag
        source_record.update(
            rpm_version=resolved_version,
            toolchain=toolchain,
            components=list(selected_components),
        )
        (stage_pkg / "source.json").write_text(json.dumps(source_record, indent=2) + "\n", "utf-8")

        cargo_cmd = [
            *select_cargo_command(cargo, toolchain), "vendor", "--respect-source-config",
            "--locked", "--versioned-dirs", "--manifest-path", f"{selected_components[0]}/Cargo.toml",
            *(arg for extra in selected_components[1:] for arg in ("--sync", f"{extra}/Cargo.toml")),
            "vendor",
        ]
        vendor_stdout = run(cargo_cmd, stage_pkg, active_cancel, 1200).decode("utf-8")

        vendor_dir = stage_pkg / "vendor"
        vendor_dir.mkdir(exist_ok=True)
        vendor_overlay = stage / "vendor-overlay"
        (vendor_overlay / ".cargo").mkdir(parents=True)
        (vendor_overlay / ".cargo/config.toml").write_text(
            normalize_vendor_config(vendor_stdout, stage, stage_pkg), "utf-8"
        )
        vendor_dir.rename(vendor_overlay / "vendor")

        source_tar = stage / f"{archive_prefix}.tar.gz"
        vendor_tar = stage / f"{archive_prefix}-vendor.tar.gz"
        write_reproducible_tar_gz([(stage_pkg, archive_prefix)], source_tar, epoch, active_cancel)
        write_reproducible_tar_gz(
            [(vendor_overlay / ".cargo", ".cargo"), (vendor_overlay / "vendor", "vendor")],
            vendor_tar,
            epoch,
            active_cancel,
        )

        source_sha, vendor_sha = digest(source_tar, active_cancel), digest(vendor_tar, active_cancel)
        installed_source = _atomic_install(source_tar, sources_dir / source_tar.name, overwrite)
        installed_vendor = _atomic_install(vendor_tar, sources_dir / vendor_tar.name, overwrite)
        if write_checksums:
            sums_stage = stage / "SHA256SUMS"
            sums_stage.write_text(
                f"{source_sha}  {source_tar.name}\n{vendor_sha}  {vendor_tar.name}\n", "utf-8"
            )
            _atomic_install(sums_stage, sources_dir / "SHA256SUMS", overwrite)

        target_spec = (
            spec_output.resolve()
            if spec_output is not None
            else (spec_dir.resolve() / f"{resolved_pkg_name}.spec" if spec_dir is not None else None)
        )
        rendered_spec = (
            render_spec_text(spec_text, spec_label, target_spec, resolved_version)
            if spec_text is not None and target_spec is not None
            else None
        )
        return {
            "package_name": resolved_pkg_name,
            "version": resolved_version,
            "commit": commit,
            "tag": tag,
            "toolchain": toolchain,
            "components": list(selected_components),
            "source_archive": str(installed_source),
            "source_sha256": source_sha,
            "vendor_archive": str(installed_vendor),
            "vendor_sha256": vendor_sha,
            "spec_file": str(rendered_spec) if rendered_spec is not None else None,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--sources-dir", type=Path, required=True)
    parser.add_argument("--version", default=os.environ.get("VERSION") or None)
    parser.add_argument("--candidate", default=os.environ.get("AW_CANDIDATE") or None)
    parser.add_argument("--package-name", default=os.environ.get("AW_PACKAGE_NAME") or None)
    parser.add_argument(
        "--repository-url", default=os.environ.get("AW_REPOSITORY_URL", DEFAULT_REPOSITORY_URL)
    )
    parser.add_argument("--tag-prefix", default=os.environ.get("AW_TAG_PREFIX", DEFAULT_TAG_PREFIX))
    parser.add_argument("--require-tag", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--component", action="append", default=[])
    parser.add_argument("--legal-file", action="append", default=[])
    parser.add_argument("--spec-template", type=Path)
    parser.add_argument("--spec-output", type=Path)
    parser.add_argument("--spec-dir", type=Path)
    parser.add_argument("--python", default=os.environ.get("PYTHON", sys.executable))
    parser.add_argument("--cargo", default=os.environ.get("CARGO", "cargo"))
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--write-checksums", action="store_true")
    args = parser.parse_args()

    cancel = Cancellation()
    cancel.register()
    try:
        report = stage_rpm_inputs(
            args.repo, args.sources_dir, version=args.version, candidate=args.candidate,
            package_name=args.package_name, repository_url=args.repository_url,
            tag_prefix=args.tag_prefix, require_tag=args.require_tag, allow_dirty=args.allow_dirty,
            components=args.component or None, legal_files=args.legal_file or None,
            spec_template=args.spec_template, spec_output=args.spec_output, spec_dir=args.spec_dir,
            python=args.python, cargo=args.cargo, overwrite=args.overwrite,
            write_checksums=args.write_checksums, cancel=cancel,
        )
        print(json.dumps(report, indent=2))
    except (OSError, RuntimeError, ValueError, KeyError, tarfile.TarError) as error:
        parser.exit(1, f"aw rpm source: {error}\n")


if __name__ == "__main__":
    main()
