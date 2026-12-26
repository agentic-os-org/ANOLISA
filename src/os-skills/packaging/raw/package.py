#!/usr/bin/env python3
"""Build deterministic raw packages from the tracked OS Skills payload."""

import argparse
import datetime
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from release_catalog import check_payload, read_catalog, release_manifest


_HAS_SAFE_PATH_OPEN = (
    os.open in getattr(os, "supports_dir_fd", ())
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_payload_file(source_root: bytes, relative_path: bytes, display_path: str) -> bytes:
    """Walk payload directories by dir_fd without following any symlink."""
    from stat import S_ISREG

    error_message = f"skill payload must be a regular file: {display_path}"
    parts = relative_path.split(b"/")
    if not parts or any(part in (b"", b".", b"..") for part in parts):
        raise ValueError(error_message)
    current = None
    if _HAS_SAFE_PATH_OPEN:
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        file_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            current = os.open(source_root, directory_flags)
            for part in parts[:-1]:
                next_descriptor = os.open(part, directory_flags, dir_fd=current)
                os.close(current)
                current = next_descriptor
            descriptor = os.open(parts[-1], file_flags, dir_fd=current)
        except OSError as error:
            raise ValueError(error_message) from error
        finally:
            if current is not None:
                os.close(current)
    else:
        # Platforms without openat/O_NOFOLLOW retain the leaf-file checks.
        fallback_flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            descriptor = os.open(os.path.join(source_root, relative_path), fallback_flags)
        except OSError as error:
            raise ValueError(error_message) from error
    try:
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(error_message)
    except OSError as error:
        os.close(descriptor)
        raise ValueError(error_message) from error
    except ValueError:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


def decode_git_path(raw: bytes) -> str:
    """Decode one NUL-delimited path from ``git ls-files -z``.

    Git emits raw path bytes regardless of locale. Decode them as UTF-8 (the
    repository's path encoding) rather than via ``os.fsdecode``, whose result
    depends on the process locale: under C it applies ``surrogateescape`` and
    yields lone surrogates that make the SBOM name diverge from the tar member
    name (#10783).
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"git path is not valid UTF-8: {raw!r}") from error


def package(source: Path, output: Path, version: str, arch: str, epoch: int) -> Path:
    released = read_catalog(source)
    check_payload(source, released)
    source_contract = release_manifest(
        (source / "component.toml").read_text(encoding="utf-8"), released
    )
    manifest = tomllib.loads(source_contract)
    if manifest["component"]["name"] != "os-skills" or manifest["component"]["version"] != version:
        raise ValueError("component.toml identity does not match the requested release")
    old_adapter = 'trust = "first-party"\ndest = "{datadir}/skills"'
    new_adapter = (
        'trust = "first-party"\nsource = ".anolisa"\n'
        'dest = "{datadir}/adapters/os-skills/{framework}"'
    )
    if (
        source_contract.count('anolisa_min_version = "0.1.15"') != 1
        or source_contract.count('modes = ["system"]') != 1
        or source_contract.count(old_adapter) != 2
    ):
        raise ValueError("component.toml raw contract source has changed")
    contract = source_contract.replace(
        'anolisa_min_version = "0.1.15"', 'anolisa_min_version = "0.1.16"'
    )
    contract = contract.replace('modes = ["system"]', 'modes = ["user", "system"]')
    for framework in ("openclaw", "hermes"):
        contract = contract.replace(old_adapter, new_adapter.replace("{framework}", framework), 1)
    contract += "\n" + (Path(__file__).with_name("layout.toml")).read_text(encoding="utf-8")
    raw_manifest = tomllib.loads(contract)
    platform = raw_manifest["component"]["platform"]
    if "linux" not in platform["os"] or arch not in platform["arch"]:
        raise ValueError(f"raw contract does not support linux/{arch}")
    for adapter in raw_manifest["adapters"]:
        if adapter["source"] != ".anolisa" or adapter["dest"] != (
            f"{{datadir}}/adapters/os-skills/{adapter['framework']}"
        ):
            raise ValueError("raw adapter path does not match the package layout")
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", "."], cwd=source, check=True, capture_output=True
    )
    # git ls-files -z writes raw path bytes (UTF-8 for UTF-8 filenames) and is
    # locale-independent. Decode them explicitly as UTF-8 instead of using
    # os.fsdecode(), which follows the locale: under the C locale it applies
    # surrogateescape and yields lone surrogates (e.g. "\\udcc3\\udca9" for
    # "é"). tarfile then encodes those surrogates back to the real UTF-8 bytes
    # while json.dumps() keeps the escapes, so the SBOM name no longer matches
    # the tar member. A UTF-8 path must decode to the same Unicode string in
    # every locale so both inventories agree.
    # Keep raw bytes for filesystem access: under the C locale the process
    # filesystem encoding is ASCII, so a decoded Unicode path cannot be passed
    # to os.stat/open. Byte paths address the file exactly regardless of locale.
    # Decode to Unicode only for the tar/SBOM names, where UTF-8 is required.
    tracked_bytes = sorted(name for name in result.stdout.split(b"\0") if name)
    tracked = {decode_git_path(name) for name in tracked_bytes}
    if any((directory / "SKILL.md").as_posix() not in tracked for directory in released):
        raise ValueError("every released SKILL.md must be tracked")
    source_bytes = os.fsencode(source)
    files = {".anolisa/component.toml": contract.encode()}
    for directory in released:
        for raw_name in tracked_bytes:
            path = decode_git_path(raw_name)
            directory_prefix = os.fsencode(f"{directory.as_posix()}/")
            if not raw_name.startswith(directory_prefix):
                continue
            relative = Path(raw_name[len(directory_prefix):].decode("utf-8"))
            destination = f"share/anolisa/skills/{directory.name}/{relative}"
            if destination in files:
                raise ValueError(f"duplicate package path: {destination}")
            files[destination] = _read_payload_file(source_bytes, raw_name, path)
    archive_name = f"os-skills-{version}-linux-{arch}.tar.gz"
    output.mkdir(parents=True, exist_ok=True)
    archive = output / archive_name
    directories = {"."}
    for name in files:
        directories.update(str(parent) for parent in Path(name).parents)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        staged = Path(temporary) / archive_name
        with staged.open("wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0
        ) as compressed:
            # tarfile encodes member names with the passed encoding (default:
            # the filesystem encoding). Force UTF-8 so tar names match the
            # UTF-8 SBOM names even under LC_ALL=C, where the default is ASCII.
            with tarfile.open(
                fileobj=compressed,
                mode="w",
                format=tarfile.GNU_FORMAT,
                encoding="utf-8",
            ) as tar:
                for name in sorted(directories | files.keys()):
                    entry = tarfile.TarInfo("." if name == "." else f"./{name}")
                    entry.mtime = epoch
                    if name in directories:
                        entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                        tar.addfile(entry)
                    else:
                        data = files[name]
                        entry.mode = 0o755 if name.endswith((".sh", ".py")) else 0o644
                        entry.size = len(data)
                        tar.addfile(entry, io.BytesIO(data))
        staged.replace(archive)
    archive_hash = sha256(archive.read_bytes())
    (output / f"{archive_name}.sha256").write_text(f"{archive_hash}  {archive_name}\n")
    identity = f"os-skills-{version}-linux-{arch}-tar"
    components = [
        {
            "type": "file",
            "name": name,
            "bom-ref": f"{identity}/{name}",
            "hashes": [{"alg": "SHA-256", "content": sha256(data)}],
        }
        for name, data in sorted(files.items())
    ]
    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, archive_hash)}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.fromtimestamp(epoch, datetime.UTC).isoformat(),
            "tools": [{"vendor": "ANOLISA", "name": "os-skills-packager", "version": "1"}],
            "component": {
                "type": "application",
                "name": "os-skills",
                "version": version,
                "bom-ref": identity,
                "hashes": [{"alg": "SHA-256", "content": archive_hash}],
                "properties": [
                    {"name": "anolisa:artifact:name", "value": archive_name},
                    {"name": "anolisa:target:os", "value": "linux"},
                    {"name": "anolisa:target:arch", "value": arch},
                ],
            },
        },
        "components": components,
        "dependencies": [{"ref": identity, "dependsOn": [c["bom-ref"] for c in components]}]
        + [{"ref": c["bom-ref"], "dependsOn": []} for c in components],
    }
    sbom_path = output / f"{archive_name}.cdx.json"
    sbom_path.write_text(json.dumps(sbom, sort_keys=True, separators=(",", ":")) + "\n")
    (output / f"{sbom_path.name}.sha256").write_text(
        f"{sha256(sbom_path.read_bytes())}  {sbom_path.name}\n"
    )
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--target-arch", choices=("x86_64", "aarch64"), required=True)
    parser.add_argument("--epoch", type=int, required=True)
    args = parser.parse_args()
    if args.epoch < 0:
        parser.error("epoch must be non-negative")
    try:
        print(package(args.source_dir, args.output_dir, args.version, args.target_arch, args.epoch))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"ERROR: {error}\n")
