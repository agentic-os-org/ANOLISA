"""Replay pinned public packages without installing plugins or starting services."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

from plugin_test import mounted

HERE = Path(__file__).resolve().parent
SKILLFS = Path(
    os.getenv("SKILLFS_BIN", HERE.parents[1] / "target/debug/skillfs")
).resolve()


def verify(path, digest):
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError(f"SHA-256 mismatch for {path}")


def unpack(source, cache, fetch, dest):
    repo, rev = source["repo"], source["rev"]
    archive = cache / f"{repo.replace('/', '--')}-{rev}.tar.gz"
    if fetch and not archive.exists():
        url = f"https://codeload.github.com/{repo}/tar.gz/{rev}"
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            part = Path(tmp) / "archive"
            subprocess.run(
                ["curl", "-qfsSL", "--max-filesize", "200000000", "-o", part, url],
                timeout=300,
                check=True,
            )
            verify(part, source["sha256"])
            part.replace(archive)
    else:
        verify(archive, source["sha256"])
    # GNU tar preserves the intentional dangling and out-of-tree links in
    # the conformance packages. Extract each verified archive in isolation.
    dest.mkdir()
    subprocess.run(
        ["tar", "-xzf", archive, "--no-same-owner", "--strip-components=1", "-C", dest],
        timeout=90,
        check=True,
    )


def git_tree(root):
    """Compute the Git tree ID from exported bytes, including symlink targets."""
    entries = []
    for path in root.iterdir():
        name = os.fsencode(path.name)
        if path.is_symlink():
            mode, data = b"120000", os.readlink(os.fsencode(path))
            blob = hashlib.sha1(b"blob %d\0" % len(data) + data)
        elif path.is_dir():
            entries.append((name + b"/", b"40000 " + name + b"\0" + git_tree(path)))
            continue
        else:
            mode = b"100755" if path.stat().st_mode & 0o111 else b"100644"
            blob = hashlib.sha1(b"blob %d\0" % path.stat().st_size)
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1 << 20), b""):
                    blob.update(block)
        entries.append((name, mode + b" " + name + b"\0" + blob.digest()))
    body = b"".join(value for _, value in sorted(entries))
    return hashlib.sha1(b"tree %d\0" % len(body) + body).digest()


def report(*args):
    result = subprocess.run(
        [SKILLFS, *args, "--format", "json"],
        stdout=subprocess.PIPE,
        check=False,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(
            f"{args[0]} failed with exit {result.returncode}: {result.stdout}"
        )
    return json.loads(result.stdout)


def check_mount(root, work, manifest, skills, servers):
    config, view = work / "mount.toml", work / "view"
    config.write_text(
        f"mountpoint = {json.dumps(str(view))}\n"
        f"[[packages]]\nroot = {json.dumps(str(root))}\n"
        f"project = {json.dumps(skills)}\n"
    )
    origins = report("explain", "--config", config)["skills"]
    if sorted(item["name"] for item in origins) != skills:
        raise ValueError("projected Skill names differ")
    for item in origins:
        origin = item["selected"]
        if (
            origin["package_id"] != manifest["name"]
            or origin["source"] != str(root)
            or origin.get("version") != manifest.get("version")
        ):
            raise ValueError(f"unexpected origin for {item['name']}")
    with mounted([SKILLFS, "mount", "--config", config, "--foreground"], view):
        package = view / "plugins" / manifest["name"]
        files = ["plugin.json", "README.md"]
        if servers:
            files.append("mcp.json")
        for file in files:
            if (package / file).read_bytes() != (root / file).read_bytes():
                raise ValueError(f"mounted bytes differ for {file}")
        for skill in skills:
            path = Path("skills") / skill / "SKILL.md"
            if (package / path).read_bytes() != (view / path).read_bytes():
                raise ValueError(f"projection differs for {skill}")


def check_package(root, package, mount):
    if git_tree(root).hex() != package["tree"]:
        raise ValueError("package tree ID mismatch")
    result = report("validate", "--package", root)
    if not result["accepted"]:
        raise ValueError("package rejected")
    skills = sorted(s["name"] for s in result["skills"])
    servers = sorted(f"{s['name']}:{s['type']}" for s in result["servers"])
    diagnostics = sorted(
        f"{d['severity']} {d['path']}#{d['json_pointer']}"
        for d in result["diagnostics"]
    )
    for key, actual in (
        ("skills", skills),
        ("servers", servers),
        ("diagnostics", diagnostics),
    ):
        expected = Counter(package.get(key, []))
        found = Counter(actual)
        if expected != found:
            raise ValueError(
                f"{key} missing {expected - found}, extra {found - expected}"
            )
    if mount:
        with tempfile.TemporaryDirectory() as tmp:
            check_mount(root, Path(tmp).resolve(), result["manifest"], skills, servers)
    return len(skills), len(servers), len(diagnostics)


def category(source, package):
    if source["repo"] == "agentplugins/agent-plugins-conformance":
        return "conformance"
    if package.get("skills"):
        return "combined" if package.get("servers") else "skills-only"
    return "mcp-only" if package.get("servers") else "discovery-only"


def check_coverage(sources):
    seen = set()
    counts = Counter()
    for source in sources:
        for package in source["package"]:
            key = (source["repo"], source["rev"], package["path"])
            if key in seen:
                raise ValueError(f"duplicate snapshot: {key}")
            seen.add(key)
            counts[category(source, package)] += 1
    required = ("skills-only", "mcp-only", "combined")
    if (
        sum(counts[k] for k in required) < 20
        or not all(counts[k] for k in required)
        or counts["discovery-only"] < 2
        or counts["conformance"] < 2
    ):
        raise ValueError(
            "expected 24 snapshots including 20 functional public packages"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cache", type=Path, required=True, help="directory of source archives"
    )
    parser.add_argument(
        "--fetch", action="store_true", help="download missing archives"
    )
    parser.add_argument(
        "--mount", action="store_true", help="also check live FUSE views"
    )
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    with (HERE / "corpus.lock.toml").open("rb") as lock:
        sources = tomllib.load(lock)["archive"]
    check_coverage(sources)
    os.environ.setdefault("RUST_LOG", "error")
    return replay(sources, args.cache, args.fetch, args.mount)


def replay(sources, cache, fetch, mount):
    passed = failed = skills = servers = 0
    for source in sources:
        label = f"{source['repo']}@{source['rev'][:10]}"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp).resolve() / "source"
            print(f"Checking {label}", flush=True)
            try:
                unpack(source, cache, fetch, dest)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                for package in source["package"]:
                    print(f"FAIL {label}/{package['path']}  {error}", flush=True)
                    failed += 1
                continue
            for package in source["package"]:
                path = package["path"]
                print(f"  {path} ({category(source, package)})", flush=True)
                try:
                    n_skills, n_servers, diagnostics = check_package(
                        dest / path, package, mount
                    )
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    subprocess.SubprocessError,
                ) as error:
                    print(f"FAIL {label}/{path}  {error}", flush=True)
                    failed += 1
                    continue
                print(
                    f"PASS {label}/{path}  {n_skills} Skills, {n_servers} MCP servers, {diagnostics} diagnostics",
                    flush=True,
                )
                passed += 1
                skills += n_skills
                servers += n_servers
    if failed:
        print(f"Packages: {failed} failed, {passed} passed.")
        return 1
    print(f"Passed {passed} packages, {skills} Skills, {servers} MCP servers.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
