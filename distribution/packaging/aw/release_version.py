"""Require one version across the AW release binaries and SDK packages."""

import json
from pathlib import Path
import tomllib

from sdk_candidate import SDK_PACKAGES

BUNDLED_PROVIDER_DIRS = (
    "providers/agent-sec-core",
    "providers/tokenless",
    "providers/ws-ckpt",
)


def release_version(repo: Path) -> str:
    versions = {}
    crate_manifests = sorted((repo / "src/aw/crates").glob("*/Cargo.toml"))
    if not crate_manifests:
        raise ValueError("missing AW crate Cargo.toml manifests")
    provider_manifests = [
        repo / directory / "Cargo.toml" for directory in BUNDLED_PROVIDER_DIRS
    ]
    for manifest in [*crate_manifests, *provider_manifests]:
        package = tomllib.loads(manifest.read_text())["package"]
        versions[str(manifest.relative_to(repo))] = package["version"]
    for directory in BUNDLED_PROVIDER_DIRS:
        manifest = f"{directory}/capabilities.json"
        versions[manifest] = json.loads((repo / manifest).read_text("utf-8"))["version"]
    for kind, _, directory in SDK_PACKAGES:
        if kind == "npm":
            version = json.loads((repo / directory / "package.json").read_text())["version"]
        else:
            project = tomllib.loads((repo / directory / "pyproject.toml").read_text())["project"]
            version = project["version"]
        versions[directory] = version
    version = versions["src/aw/crates/aw-cli/Cargo.toml"]
    if any(value != version for value in versions.values()):
        raise ValueError(f"inconsistent AW release versions: {versions}")
    return version


if __name__ == "__main__":
    print(release_version(Path(__file__).resolve().parents[3]))
