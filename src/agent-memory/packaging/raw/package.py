#!/usr/bin/env python3
"""Package explicit, hash-bound agent-memory build outputs without rebuilding."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
import json
import os
import struct
import tarfile
import tempfile
import tomllib
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "release", Path(__file__).with_name("verify-release.py")
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

adapter_spec = importlib.util.spec_from_file_location(
    "adapter_inventory", Path(__file__).resolve().parents[1] / "stage-adapter.py"
)
adapter_inventory = importlib.util.module_from_spec(adapter_spec)
adapter_spec.loader.exec_module(adapter_inventory)

_MAX_GZIP_EPOCH = 0xFFFFFFFF


def _require_regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {path}")
    return path


def _read_utf8_regular(path: Path, label: str) -> str:
    return _require_regular_file(path, label).read_text(encoding="utf-8")


def _expect_mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _expect_str_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    return value


def package(args: argparse.Namespace) -> Path:
    """Validate input bytes and write a deterministic raw archive."""
    if "AWPRJ" in os.environ and os.environ["AWPRJ"] != "anolisa":
        raise ValueError(
            "raw payload requires AWPRJ=anolisa; "
            "use make install DESTDIR=<temporary-root> for independent layouts"
        )
    root = args.source_dir
    version = release.verify(root)
    binary = _require_regular_file(args.bin_dir / "agent-memory", "agent-memory binary")
    blob = binary.read_bytes()
    if not os.access(binary, os.X_OK):
        raise ValueError("agent-memory binary is not executable")
    if len(blob) < 64 or blob[:6] != b"\x7fELF\x02\x01":
        raise ValueError("agent-memory is not a 64-bit little-endian ELF")
    if struct.unpack_from("<H", blob, 18)[0] != {"x86_64": 62, "aarch64": 183}[args.target_arch]:
        raise ValueError("ELF architecture does not match target")
    plugin = _require_regular_file(args.plugin_dir / "index.js", "plugin bundle").read_bytes()
    if not plugin:
        raise ValueError("plugin bundle is empty")
    metadata = _expect_mapping(
        tomllib.loads(_read_utf8_regular(args.metadata, "build metadata")),
        "build metadata",
    )
    for key, expected in (
        ("version", version),
        ("target_os", "linux"),
        ("target_arch", args.target_arch),
    ):
        if metadata[key] != expected:
            raise ValueError(f"build metadata {key} does not match {expected}")
    binaries_meta = _expect_mapping(metadata["binaries"], "build metadata binaries")
    if binaries_meta["agent-memory"] != hashlib.sha256(blob).hexdigest():
        raise ValueError("agent-memory hash does not match build metadata")
    plugin_meta = _expect_mapping(metadata["plugin"], "build metadata plugin")
    if plugin_meta["sha256"] != hashlib.sha256(plugin).hexdigest():
        raise ValueError("plugin hash does not match build metadata")
    contract_template = _read_utf8_regular(
        root / "packaging/anolisa/raw/component.toml.in",
        "raw component.toml.in",
    )
    if "@VERSION@" not in contract_template:
        raise ValueError("raw contract template is missing @VERSION@ placeholder")
    contract = contract_template.replace("@VERSION@", version)
    contract_doc = _expect_mapping(tomllib.loads(contract), "raw component.toml")
    component_doc = _expect_mapping(contract_doc["component"], "raw contract component")
    platform = _expect_mapping(component_doc["platform"], "raw contract platform")
    supported_os = _expect_str_list(platform["os"], "raw contract platform.os")
    supported_arch = _expect_str_list(platform["arch"], "raw contract platform.arch")
    if "linux" not in supported_os or args.target_arch not in supported_arch:
        raise ValueError("raw contract does not support target")
    files = {
        ".anolisa/component.toml": (contract.encode("utf-8"), 0o644),
        "bin/agent-memory": (blob, 0o755),
        "adapters/agent-memory/openclaw/dist/index.js": (plugin, 0o644),
    }
    sources = {
        "share/anolisa/agent-memory/default.toml": "config/default.toml",
        "share/anolisa/agent-memory/anolisa-memory@.service": "packaging/systemd/anolisa-memory@.service.in",
    }
    for relative, source in adapter_inventory.runtime_files(
        root / "adapters/agent-memory", args.plugin_dir
    ).items():
        # Keep the metadata-verified index bytes even if the build tree changes later.
        if relative == Path("openclaw/dist/index.js"):
            continue
        files[f"adapters/agent-memory/{relative}"] = (
            _require_regular_file(source, str(relative)).read_bytes(),
            0o755 if source.suffix == ".sh" else 0o644,
        )
    for destination, source in sources.items():
        files[destination] = (
            _require_regular_file(root / source, source).read_bytes(),
            0o755 if source.endswith(".sh") else 0o644,
        )
    mcp = _expect_mapping(
        json.loads(_read_utf8_regular(root / "config/mcp-server.json", "config/mcp-server.json")),
        "config/mcp-server.json",
    )
    mcp["command"] = "{bindir}/agent-memory"
    files["share/anolisa/mcp-servers/agent-memory.json"] = (
        (json.dumps(mcp, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        0o644,
    )
    directories = {"."}
    for name in files:
        directories.update(str(parent) for parent in Path(name).parents)
    output_dir = Path(os.path.normpath(os.path.abspath(args.output_dir)))
    if output_dir.is_symlink():
        raise ValueError(f"output directory path must not be a symlink: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"agent-memory-{version}-linux-{args.target_arch}.tar.gz"
    if output.is_symlink():
        raise ValueError(f"output archive path must not be a symlink: {output}")
    # Write atomically so a failed package cannot be mistaken for a usable archive.
    with tempfile.TemporaryDirectory(dir=output_dir) as work:
        temporary = Path(work) / output.name
        with temporary.open("wb") as raw, gzip.GzipFile(
            filename="", mode="wb", fileobj=raw, mtime=0
        ) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.GNU_FORMAT) as tar:
                for name in sorted(directories | files.keys()):
                    entry = tarfile.TarInfo("." if name == "." else f"./{name}")
                    entry.mtime = args.epoch
                    if name in directories:
                        entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                        tar.addfile(entry)
                    else:
                        data, entry.mode = files[name]
                        entry.size = len(data)
                        tar.addfile(entry, io.BytesIO(data))
        temporary.replace(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--bin-dir", required=True, type=Path)
    parser.add_argument("--plugin-dir", required=True, type=Path)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--target-os", choices=("linux",), default="linux")
    parser.add_argument("--target-arch", choices=("x86_64", "aarch64"), required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--epoch", required=True, type=int)
    args = parser.parse_args()
    try:
        if args.epoch < 0 or args.epoch > _MAX_GZIP_EPOCH:
            raise ValueError(f"epoch must be between 0 and {_MAX_GZIP_EPOCH}")
        print(package(args))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"ERROR: {error}\n")


if __name__ == "__main__":
    main()
