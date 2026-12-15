"""Require one version across the AW release binaries and SDK packages."""

import json
from pathlib import Path
import re

try:
    import tomllib
except ImportError:  # Python 3.9/3.10, which build-env.sh admits for build helpers.
    tomllib = None

from sdk_candidate import SDK_PACKAGES

BUNDLED_PROVIDER_DIRS = (
    "providers/agent-sec-core",
    "providers/tokenless",
)

_TABLE_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*$", re.MULTILINE)
_SCALAR_RE = re.compile(r"""^\s*version\s*=\s*["']([^"']+)["']""", re.MULTILINE)


def table_version(manifest: Path, table: str) -> str:
    """Read `table.version` from one manifest, with or without `tomllib`."""
    text = manifest.read_text(encoding="utf-8")
    if tomllib is not None:
        return tomllib.loads(text)[table]["version"]
    # Only the scalar version of two known tables is needed here, so slice the
    # requested table out of the text instead of shipping a TOML parser.
    headers = [(match.start(), match.group(1).strip()) for match in _TABLE_RE.finditer(text)]
    for index, (start, name) in enumerate(headers):
        if name != table:
            continue
        end = headers[index + 1][0] if index + 1 < len(headers) else len(text)
        match = _SCALAR_RE.search(text[start:end])
        if match is not None:
            return match.group(1)
        break
    raise ValueError(f"{manifest}: no {table}.version field")


def release_version(repo: Path) -> str:
    versions = {}
    crate_manifests = sorted((repo / "src/aw/crates").glob("*/Cargo.toml"))
    if not crate_manifests:
        raise ValueError("missing AW crate Cargo.toml manifests")
    provider_manifests = [
        repo / directory / "Cargo.toml" for directory in BUNDLED_PROVIDER_DIRS
    ]
    for manifest in [*crate_manifests, *provider_manifests]:
        versions[str(manifest.relative_to(repo))] = table_version(manifest, "package")
    for kind, _, directory in SDK_PACKAGES:
        if kind == "npm":
            version = json.loads((repo / directory / "package.json").read_text())["version"]
        else:
            version = table_version(repo / directory / "pyproject.toml", "project")
        versions[directory] = version
    version = versions["src/aw/crates/aw-cli/Cargo.toml"]
    if any(value != version for value in versions.values()):
        raise ValueError(f"inconsistent AW release versions: {versions}")
    return version


if __name__ == "__main__":
    print(release_version(Path(__file__).resolve().parents[3]))
