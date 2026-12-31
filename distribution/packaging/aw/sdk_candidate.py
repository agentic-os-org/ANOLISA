"""Build core and optional SDKs from a fixed Git commit and inspect matching RPMs."""

from __future__ import annotations

import argparse
from collections.abc import Collection
import json
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import zipfile

from common import Cancellation, digest, run
from package import publish

DEFAULT_PACKAGES = frozenset({"aw", "aw-provider-sec-core", "aw-provider-tokenless"})
PACKAGES = set(DEFAULT_PACKAGES)
SPEC_NAME_RE = re.compile(r"^Name:\s*(\S+)\s*$", re.MULTILINE)
SPEC_SUBPACKAGE_RE = re.compile(r"^%package\s+(-n\s+)?(\S+)\s*$", re.MULTILINE)
SPEC_FILES_RE = re.compile(r"^%files(?:\s+(.*))?$", re.MULTILINE)
SPEC_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BUNDLED_MACRO_RE = re.compile(
    r"(?:%\{\!\?aw_bundled_providers:%global\s+aw_bundled_providers\s+([^}]+)\}"
    r"|^%global\s+aw_bundled_providers\s+(.+)$)",
    re.MULTILINE,
)


def parse_spec_bundled_providers(spec_text: str) -> list[tuple[str, str]]:
    """Extract <provider_dir>:<role> entries from the spec's aw_bundled_providers macro."""
    match = BUNDLED_MACRO_RE.search(spec_text)
    if match is None:
        raise ValueError("RPM spec is missing aw_bundled_providers macro")
    raw_entries = (match.group(1) or match.group(2) or "").split()
    if not raw_entries:
        raise ValueError("RPM spec aw_bundled_providers macro must not be empty")
    entries: list[tuple[str, str]] = []
    seen_dirs: set[str] = set()
    seen_roles: set[str] = set()
    for item in raw_entries:
        if item.count(":") != 1:
            raise ValueError(f"invalid aw_bundled_providers entry {item!r}; expected <dir>:<role>")
        dir_name, role = item.split(":", 1)
        if not SPEC_TOKEN_RE.fullmatch(dir_name) or not SPEC_TOKEN_RE.fullmatch(role):
            raise ValueError(f"invalid aw_bundled_providers entry {item!r}")
        if dir_name in seen_dirs or role in seen_roles:
            raise ValueError(f"duplicate aw_bundled_providers entry {item!r}")
        seen_dirs.add(dir_name)
        seen_roles.add(role)
        entries.append((dir_name, role))
    return entries


def check_spec_provider_bijection(
    spec_text: str,
    package_name: str,
    staged_entries: list[tuple[str, str]],
) -> None:
    """Require 1:1 parity across staged workspaces, aw_bundled_providers, %package, and %files."""
    spec_base = parse_spec_base_name(spec_text)
    if spec_base != package_name:
        raise ValueError(
            f"requested package name {package_name!r} does not match spec Name {spec_base!r}"
        )
    staged_packages = {
        package_name,
        *(f"{package_name}-provider-{role}" for _, role in staged_entries),
    }
    spec_packages = parse_spec_packages(spec_text)
    if unconfigured := sorted(staged_packages - spec_packages):
        raise ValueError(
            "staged Provider packages have no matching %package in RPM spec: "
            + ", ".join(unconfigured)
        )
    if missing_sources := sorted(spec_packages - staged_packages):
        raise ValueError(
            "RPM spec declares subpackages missing from staged components: "
            + ", ".join(missing_sources)
        )
    files_packages = parse_spec_files_packages(spec_text)
    if files_packages != spec_packages:
        raise ValueError(
            f"RPM spec %files sections ({sorted(files_packages)}) do not match "
            f"%package declarations ({sorted(spec_packages)})"
        )
    macro_entries = parse_spec_bundled_providers(spec_text)
    if set(macro_entries) != set(staged_entries):
        actual_str = " ".join(f"{d}:{r}" for d, r in sorted(macro_entries))
        expected_str = " ".join(f"{d}:{r}" for d, r in sorted(staged_entries))
        raise ValueError(
            f"RPM spec aw_bundled_providers ({actual_str!r}) does not match "
            f"staged Provider workspaces ({expected_str!r})"
        )


def parse_spec_base_name(spec_text: str) -> str:
    """Extract the base Name header from an RPM spec or spec template."""
    name_match = SPEC_NAME_RE.search(spec_text)
    if name_match is None:
        raise ValueError("RPM spec is missing Name header")
    return name_match.group(1).strip()


def parse_spec_packages(spec_text: str) -> set[str]:
    """Extract declared binary RPM names from an RPM spec or spec template."""
    base_name = parse_spec_base_name(spec_text)
    packages = {base_name}
    for match in SPEC_SUBPACKAGE_RE.finditer(spec_text):
        explicit_name = bool(match.group(1))
        expanded = match.group(2).replace("%{name}", base_name)
        packages.add(expanded if explicit_name else f"{base_name}-{expanded}")
    return packages


def parse_spec_files_packages(spec_text: str) -> set[str]:
    """Extract binary RPM names owning a %files section in an RPM spec."""
    base_name = parse_spec_base_name(spec_text)
    packages: set[str] = set()
    for match in SPEC_FILES_RE.finditer(spec_text):
        tokens = (match.group(1) or "").split()
        idx = 0
        explicit_name = False
        subpkg: str | None = None
        while idx < len(tokens):
            token = tokens[idx]
            if token == "-f":
                idx += 2
                continue
            if token == "-n" and idx + 1 < len(tokens):
                explicit_name = True
                subpkg = tokens[idx + 1]
                idx += 2
                continue
            subpkg = token
            idx += 1
        if subpkg is None:
            packages.add(base_name)
        else:
            expanded = subpkg.replace("%{name}", base_name)
            packages.add(expanded if explicit_name else f"{base_name}-{expanded}")
    return packages


def expected_rpm_packages(
    repo: Path | None = None,
    candidate: str | None = None,
    cancel: Cancellation | None = None,
) -> set[str]:
    """Resolve expected RPM names from the candidate commit rather than worktree files."""
    if repo is not None and candidate is not None:
        active_cancel = cancel or Cancellation()
        spec_rel = "src/aw/packaging/rpm/aw.spec.in"
        present = (
            run(
                ["git", "ls-tree", "--name-only", candidate, "--", spec_rel],
                repo,
                active_cancel,
                30,
            )
            .decode()
            .splitlines()
        )
        if spec_rel in present:
            spec_text = run(
                ["git", "show", f"{candidate}:{spec_rel}"],
                repo,
                active_cancel,
                30,
            ).decode("utf-8")
            return parse_spec_packages(spec_text)
    return set(DEFAULT_PACKAGES)
SDK_PACKAGES = (
    ("npm", "core", "src/aw/sdk/typescript"),
    ("npm", "qoder", "src/aw/sdk/typescript-adapters/qoder"),
    ("npm", "deepseek-harness", "src/aw/sdk/typescript-adapters/deepseek-harness"),
    ("npm", "openclaw", "src/aw/sdk/typescript-adapters/openclaw"),
    ("npm", "pi", "src/aw/sdk/typescript-adapters/pi"),
    ("wheel", "core", "src/aw/sdk/python"),
    ("wheel", "claude", "src/aw/sdk/python-adapters/claude"),
    ("wheel", "qwenpaw", "src/aw/sdk/python-adapters/qwenpaw"),
)
EXPECTED_SDK_KEYS = {(kind, component) for kind, component, _ in SDK_PACKAGES}


def commit_id(repo: Path, requested: str, cancel: Cancellation) -> str:
    """Require an immutable full commit, independent of checkout modifications."""
    if not re.fullmatch(r"[0-9a-f]{40}", requested):
        raise ValueError("candidate must be a full lowercase Git commit SHA")
    actual = run(
        ["git", "rev-parse", "--verify", requested + "^{commit}"], repo, cancel, 30
    )
    if actual.decode().strip() != requested:
        raise ValueError("candidate does not resolve to the requested commit")
    return requested


def sdk_payload(path: Path) -> dict[str, bytes]:
    """Read shipped files without extracting untrusted package paths."""
    result = {}
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            for item in archive.infolist():
                if not item.is_dir():
                    if item.filename in result:
                        raise ValueError("duplicate wheel member: " + item.filename)
                    result[item.filename] = archive.read(item)
    else:
        with tarfile.open(path, "r:gz") as archive:
            for item in archive:
                if item.isdir():
                    continue
                if not item.isfile() or not item.name.startswith("package/"):
                    raise ValueError("unexpected npm member: " + item.name)
                if item.name in result:
                    raise ValueError("duplicate npm member: " + item.name)
                source = archive.extractfile(item)
                if source is None:
                    raise ValueError("unreadable npm member: " + item.name)
                result[item.name] = source.read()
    return result


def check_core_boundary(
    kind: str, component: str, payload: dict[str, bytes]
) -> None:
    """Reject framework-private adapter bridges bundled inside core SDK artifacts."""
    if component != "core":
        return
    if kind == "wheel":
        forbidden = sorted(
            name for name in payload if name.startswith(("aw_sdk/_native/", "aw_sdk/_native\\"))
        )
        if forbidden:
            raise ValueError(
                "core Python wheel must not bundle framework adapters: "
                + ", ".join(forbidden[:3])
            )
    elif kind == "npm":
        forbidden = sorted(
            name
            for name in payload
            if name.startswith(
                ("package/dist/native/qoder-sdk/", "package/dist/native/pi/", "package/dist/native/deepseek-harness/",
                 "package/dist/native/openclaw/")
            )
        )
        if forbidden:
            raise ValueError(
                "core npm package must not bundle framework adapters: "
                + ", ".join(forbidden[:3])
            )


def build(
    repo: Path, candidate: str, output: Path, python: str, cancel: Cancellation
) -> dict:
    """Build only archived candidate sources; publish a receipt after all succeed."""
    commit_id(repo, candidate, cancel)
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("output directory must be empty")
    with tempfile.TemporaryDirectory(
        prefix="aw-sdk-candidate-", dir=output
    ) as directory:
        root = Path(directory)
        archive = root / "source.tar"
        # Older SDK candidates predate the shared Linux TID ABI.
        header = "providers/agent-sec-core/include/tid_session_abi.h"
        headers = run(
            ["git", "ls-tree", "--name-only", candidate, "--", header], repo, cancel, 30
        ).decode().splitlines()
        run(
            [
                "git",
                "archive",
                "--output",
                str(archive),
                candidate,
                "LICENSE",
                "src/aw",
                *headers,
            ],
            repo,
            cancel,
            60,
        )
        source = root / "source"
        source.mkdir()
        run(["tar", "-xf", str(archive), "-C", str(source)], root, cancel, 60)
        packages = root / "packages"
        packages.mkdir()
        staged_paths: list[Path] = []
        records: list[dict] = []
        seen_names: set[str] = set()
        for kind, component, rel_dir in SDK_PACKAGES:
            stage = root / f"stage-{kind}-{component}"
            stage.mkdir()
            if kind == "npm":
                run(
                    ["npm", "pack", "--offline", "--pack-destination", str(stage)],
                    source / rel_dir,
                    cancel,
                    120,
                )
                (built,) = stage.glob("*.tgz")
            else:
                run(
                    [
                        python,
                        "-m",
                        "pip",
                        "wheel",
                        "--no-build-isolation",
                        "--no-deps",
                        "--no-index",
                        str(source / rel_dir),
                        "--wheel-dir",
                        str(stage),
                    ],
                    source,
                    cancel,
                    120,
                )
                (built,) = stage.glob("*.whl")
            if built.name in seen_names:
                raise ValueError("duplicate SDK artifact filename: " + built.name)
            seen_names.add(built.name)
            target = packages / built.name
            built.rename(target)
            payload = sdk_payload(target)
            check_core_boundary(kind, component, payload)
            staged_paths.append(target)
            records.append(
                {
                    "kind": kind,
                    "component": component,
                    "file": target.name,
                    "sha256": digest(target, cancel),
                    "files": len(payload),
                }
            )
        python_tools = json.loads(
            run(
                [
                    python,
                    "-c",
                    "import importlib.metadata, json; "
                    "print(json.dumps({name: importlib.metadata.version(name) "
                    "for name in ('pip', 'setuptools', 'wheel')}))",
                ],
                root,
                cancel,
                10,
            )
        )
        receipt = {
            "schema": "aw-sdk-candidate/v4",
            "commit": candidate,
            "artifacts": records,
            "tools": {
                "node": run(["node", "--version"], root, cancel, 10).decode().strip(),
                "npm": run(["npm", "--version"], root, cancel, 10).decode().strip(),
                "python": run([python, "--version"], root, cancel, 10).decode().strip(),
                **python_tools,
            },
            "acceptance": "package-build-only",
        }
        receipt_path = packages / "sdk-candidate.json"
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
        publish([*staged_paths, receipt_path], output, cancel)
        return receipt


def sdk_records(candidate: str, receipt_path: Path) -> list[dict]:
    """Read the complete, typed SDK receipt for this candidate."""
    receipt = json.loads(receipt_path.read_text())
    if not isinstance(receipt, dict):
        raise ValueError("SDK receipt must be an object")
    if receipt.get("schema") == "aw-sdk-candidate/v1":
        raise ValueError(
            "legacy aw-sdk-candidate/v1 receipts (2-artifact layout) must be "
            "verified with the matching pre-split candidate revision"
        )
    if receipt.get("schema") == "aw-sdk-candidate/v2":
        raise ValueError("verify six-package v2 receipts with the matching candidate revision")
    if (
        receipt.get("schema") != "aw-sdk-candidate/v4"
        or receipt.get("commit") != candidate
    ):
        raise ValueError("SDK receipt candidate mismatch")
    records = receipt.get("artifacts", [])
    if (
        not isinstance(records, list)
        or len(records) != len(SDK_PACKAGES)
        or any(
            not isinstance(row, dict)
            or any(
                not isinstance(row.get(key), str)
                for key in ("kind", "component", "file", "sha256")
            )
            for row in records
        )
        or {(row["kind"], row["component"]) for row in records} != EXPECTED_SDK_KEYS
    ):
        raise ValueError(
            "receipt must contain the complete core and optional SDK artifact set"
        )
    return records


def verify_sdk(
    repo: Path, candidate: str, receipt_path: Path, python: str, cancel: Cancellation
) -> dict:
    """Compare shipped payloads against a fresh build, not a supplied SHA alone."""
    records = sdk_records(candidate, receipt_path)
    with tempfile.TemporaryDirectory(prefix="aw-sdk-rebuild-") as directory:
        fresh = Path(directory)
        rebuilt = build(repo, candidate, fresh, python, cancel)
        expected = {
            (row["kind"], row["component"]): fresh / row["file"]
            for row in rebuilt["artifacts"]
        }
        for row in records:
            key = (row["kind"], row["component"])
            if Path(row["file"]).name != row["file"]:
                raise ValueError("SDK artifact must be next to its receipt")
            if row["file"] != expected[key].name:
                raise ValueError(
                    "SDK artifact filename differs from candidate build: " + row["file"]
                )
            path = receipt_path.parent / row["file"]
            if digest(path, cancel) != row["sha256"]:
                raise ValueError("SDK artifact checksum mismatch: " + row["file"])
            actual_payload = sdk_payload(path)
            check_core_boundary(row["kind"], row["component"], actual_payload)
            if actual_payload != sdk_payload(expected[key]):
                raise ValueError(
                    "SDK payload differs from candidate build: " + row["file"]
                )
    return {"commit": candidate, "sdk_payloads": "match-candidate-rebuild"}


def rpm_declaration(
    path: Path, cancel: Cancellation, packages: Collection[str] | None = None
) -> dict:
    """Inspect actual RPM metadata and its embedded source record without install."""
    allowed = set(PACKAGES if packages is None else packages)
    fields = (
        run(
            [
                "rpm",
                "-qp",
                "--qf",
                "%{NAME}\t%{VERSION}\t%{RELEASE}\t%{ARCH}",
                str(path),
            ],
            path.parent,
            cancel,
            30,
        )
        .decode()
        .split("\t")
    )
    if len(fields) != 4 or fields[0] not in allowed:
        raise ValueError("unexpected RPM package: " + path.name)
    name, version, release, arch = fields
    toc = (
        run(
            [
                "bash",
                "-o",
                "pipefail",
                "-c",
                'rpm2cpio "$1" | cpio --quiet -t',
                "aw-rpm-toc",
                str(path),
            ],
            path.parent,
            cancel,
            30,
        )
        .decode("utf-8")
        .splitlines()
    )
    doc_pattern = re.compile(
        rf"^([A-Za-z0-9._/-]+/share/(?:[A-Za-z0-9_.-]+/)?doc)/{re.escape(name)}/source\.json$"
    )
    matches: list[tuple[str, str]] = []
    for raw_entry in toc:
        normalized = re.sub(r"^(?:\./|/)+", "", raw_entry)
        hit = doc_pattern.fullmatch(normalized)
        if hit is not None:
            matches.append((raw_entry, "/" + hit.group(1)))
    if len(matches) != 1:
        raise ValueError("RPM must ship exactly one doc source.json: " + path.name)
    member_entry, doc_root = matches[0]
    # Fixed shell text preserves pipeline failures; filenames stay positional data.
    raw = run(
        [
            "bash",
            "-o",
            "pipefail",
            "-c",
            'rpm2cpio "$1" | cpio --quiet -i --to-stdout "$2"',
            "aw-rpm-source",
            str(path),
            member_entry,
        ],
        path.parent,
        cancel,
        30,
    )
    source = json.loads(raw)
    if not isinstance(source, dict):
        raise ValueError("RPM source record must be an object: " + path.name)
    # Archive source records use source_commit; native RPM recipes also use commit.
    commit = source.get("source_commit", source.get("commit"))
    if "source_commit" in source and "commit" in source and source["commit"] != commit:
        raise ValueError("conflicting RPM source commits: " + path.name)
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(
            "RPM source record requires a full source commit: " + path.name
        )
    return {
        "name": name,
        "version": version,
        "release": release,
        "arch": arch,
        "commit": commit,
        "doc_root": doc_root,
        "file": path.name,
        "sha256": digest(path, cancel),
    }


def check_rpm_set(
    records: list[dict], candidate: str, packages: Collection[str] | None = None
) -> None:
    """Reject incomplete, stale or mixed RPM combinations."""
    expected = set(PACKAGES if packages is None else packages)
    if len(records) != len(expected) or {row["name"] for row in records} != expected:
        names = ", ".join(sorted(expected))
        raise ValueError(f"require complete matching RPM set: {names}")
    if any(row["commit"] != candidate for row in records):
        raise ValueError("RPM declared source does not match candidate")
    if len({(row["version"], row["release"], row["arch"]) for row in records}) != 1:
        raise ValueError("RPM version, release and architecture must match")
    doc_roots = {row["doc_root"] for row in records if "doc_root" in row}
    if len(doc_roots) > 1:
        raise ValueError("RPM documentation roots must match across package set")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "verify"))
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--rpm", type=Path, action="append", default=[])
    args = parser.parse_args()
    cancel = Cancellation()
    cancel.register()
    try:
        repo = args.repo.resolve()
        commit_id(repo, args.candidate, cancel)
        if args.action == "build":
            if args.output is None or args.receipt or args.rpm:
                parser.error(
                    "build requires --output and does not accept --receipt or --rpm"
                )
            report = build(
                repo, args.candidate, args.output.resolve(), args.python, cancel
            )
        else:
            if args.receipt is None or args.output:
                parser.error("verify requires --receipt and does not accept --output")
            report = verify_sdk(
                repo, args.candidate, args.receipt.resolve(), args.python, cancel
            )
            if args.rpm:
                packages = expected_rpm_packages(repo, args.candidate, cancel)
                records = [
                    rpm_declaration(path.resolve(), cancel, packages)
                    for path in args.rpm
                ]
                check_rpm_set(records, args.candidate, packages)
                report["rpms"] = records
                report["rpm_provenance"] = (
                    "declared-source-only; require controlled offline build evidence"
                )
            report["acceptance"] = (
                "package-identity-only; native and business acceptance pending"
            )
        print(json.dumps(report, indent=2))
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        parser.exit(1, f"sdk candidate: {error}\n")


if __name__ == "__main__":
    main()
