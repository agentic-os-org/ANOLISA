#!/usr/bin/env python3
"""Regression tests for the Tokenless wheel release verifier."""

from __future__ import annotations

import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

VERSION = "1.2.3"
ACTION_DIR = Path(__file__).resolve().parent
VERIFIER = ACTION_DIR / "verify-wheels.py"
PLATFORMS = {
    ("windows", "x86_64"): "win_amd64",
    ("linux", "x86_64"): "manylinux_2_17_x86_64.manylinux2014_x86_64",
    ("linux", "aarch64"): "manylinux_2_17_aarch64.manylinux2014_aarch64",
    ("macos", "aarch64"): "macosx_11_0_arm64",
    ("macos", "x86_64"): "macosx_11_0_x86_64",
}


def binary_payload(os_name: str, architecture: str) -> bytes:
    if os_name == "windows":
        payload = bytearray(128)
        payload[:2] = b"MZ"
        struct.pack_into("<I", payload, 0x3C, 64)
        payload[64:68] = b"PE\0\0"
        struct.pack_into("<H", payload, 68, 0x8664 if architecture == "x86_64" else 0xAA64)
        struct.pack_into("<H", payload, 88, 0x20B)
        return bytes(payload)
    if os_name == "macos":
        payload = bytearray(32)
        payload[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<I", payload, 4, 0x0100000C if architecture == "aarch64" else 0x01000007)
        return bytes(payload)
    payload = bytearray(64)
    payload[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<H", payload, 18, 62 if architecture == "x86_64" else 183)
    return bytes(payload)


def add_member(archive: zipfile.ZipFile, name: str, payload: bytes, mode: int = 0o100644) -> None:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = mode << 16
    archive.writestr(info, payload)


def rename_members(path: Path, old_prefix: str, new_prefix: str) -> None:
    with zipfile.ZipFile(path) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(path, "w") as archive:
        for info, payload in members:
            if info.filename.startswith(old_prefix):
                info.filename = new_prefix + info.filename[len(old_prefix):]
            archive.writestr(info, payload)


def create_runtime(
    directory: Path,
    os_name: str,
    architecture: str,
    *,
    version: str = VERSION,
    platform: str | None = None,
    binary_architecture: str | None = None,
    executables: tuple[str, ...] | None = None,
    extension: str | None = None,
    extra_extensions: tuple[str, ...] = (),
) -> Path:
    platform = platform or PLATFORMS[(os_name, architecture)]
    path = directory / f"anolisa_tokenless-{version}-cp311-abi3-{platform}.whl"
    dist_info = f"anolisa_tokenless-{version}.dist-info"
    payload = binary_payload(os_name, binary_architecture or architecture)
    with zipfile.ZipFile(path, "w") as archive:
        add_member(
            archive,
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.4\nName: anolisa-tokenless\nVersion: {version}\n\n".encode(),
        )
        add_member(
            archive,
            f"{dist_info}/WHEEL",
            (
                "Wheel-Version: 1.0\n"
                + "".join(
                    f"Tag: cp311-abi3-{platform_tag}\n"
                    for platform_tag in platform.split(".")
                )
                + "\n"
            ).encode(),
        )
        extension = extension or ("_native.pyd" if os_name == "windows" else "_native.abi3.so")
        add_member(archive, f"anolisa_tokenless/{extension}", payload, 0o100755)
        for extra_extension in extra_extensions:
            add_member(archive, f"anolisa_tokenless/{extra_extension}", payload, 0o100755)
        add_member(archive, "anolisa_tokenless/_bin/__init__.py", b"")
        if executables is None:
            executables = ("tokenless.exe",) if os_name == "windows" else ("tokenless",)
        for executable in executables:
            add_member(archive, f"anolisa_tokenless/_bin/{executable}", payload, 0o100755)
    return path


def create_agentscope(
    directory: Path,
    *,
    version: str = VERSION,
    dependency_version: str | None = None,
) -> Path:
    dependency_version = dependency_version or version
    path = directory / f"anolisa_tokenless_agentscope-{version}-py3-none-any.whl"
    dist_info = f"anolisa_tokenless_agentscope-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as archive:
        add_member(
            archive,
            f"{dist_info}/METADATA",
            (
                "Metadata-Version: 2.4\n"
                "Name: anolisa-tokenless-agentscope\n"
                f"Version: {version}\n"
                f"Requires-Dist: anolisa-tokenless=={dependency_version}\n\n"
            ).encode(),
        )
        add_member(
            archive,
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\nTag: py3-none-any\n\n",
        )
        add_member(archive, "tokenless_agentscope/__init__.py", b"")
    return path


def run_verifier(
    directory: Path,
    *arguments: str,
    version: str = VERSION,
    expect_success: bool = True,
    expect_error: str | None = None,
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(VERIFIER),
            "--directory",
            str(directory),
            "--version",
            version,
            *arguments,
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if (result.returncode == 0) != expect_success:
        raise AssertionError(
            f"verifier returned {result.returncode}, expected success={expect_success}:\n"
            f"{result.stdout}"
        )
    if expect_error is not None and expect_error not in result.stdout:
        raise AssertionError(
            f"verifier did not report {expect_error!r}:\n{result.stdout}"
        )


def populate_aggregate(directory: Path) -> None:
    for os_name, architecture in PLATFORMS:
        create_runtime(directory, os_name, architecture)
    create_agentscope(directory)


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for os_name, architecture in PLATFORMS:
            flat = root / f"flat-{os_name}-{architecture}"
            flat.mkdir()
            create_runtime(flat, os_name, architecture)
            if (os_name, architecture) == ("linux", "x86_64"):
                create_agentscope(flat)
            run_verifier(flat, "--layout", "flat", "--os", os_name, "--arch", architecture)

            # The SDK imports `anolisa_tokenless._native`; a renamed module must
            # not clear the gate even when it carries the same native bytes.
            bad_name = root / f"bad-extension-{os_name}-{architecture}"
            bad_name.mkdir()
            wrong_suffix = "_native_extra.pyd" if os_name == "windows" else "_native_extra.abi3.so"
            create_runtime(bad_name, os_name, architecture, extension=wrong_suffix)
            # Linux x86_64 also requires the AgentScope wheel; without it the
            # verifier exits on wheel count before reaching the native check.
            if (os_name, architecture) == ("linux", "x86_64"):
                create_agentscope(bad_name)
            run_verifier(
                bad_name,
                "--layout", "flat", "--os", os_name, "--arch", architecture,
                expect_success=False,
                expect_error="has an unexpected native extension name",
            )

        # A CPython-tagged module can shadow the checked ABI3 extension on that
        # interpreter; FileFinder prefers it, so a second native candidate must
        # not clear the gate even though one allowed module is present.
        shadowed = root / "native-shadow"
        shadowed.mkdir()
        create_runtime(
            shadowed, "linux", "aarch64",
            extra_extensions=("_native.cpython-312-aarch64-linux-gnu.so",),
        )
        run_verifier(
            shadowed,
            "--layout", "flat", "--os", "linux", "--arch", "aarch64",
            expect_success=False,
            expect_error="must contain exactly one native extension",
        )

        # Two allowed basenames in one wheel are still rejected: the SDK
        # imports a single `anolisa_tokenless._native` module.
        two_native = root / "two-native"
        two_native.mkdir()
        create_runtime(
            two_native, "linux", "aarch64",
            extra_extensions=("_native.so",),
        )
        run_verifier(
            two_native,
            "--layout", "flat", "--os", "linux", "--arch", "aarch64",
            expect_success=False,
            expect_error="must contain exactly one native extension",
        )

        # A generic `_native.so` remains a valid stable-ABI extension on POSIX.
        generic = root / "generic-so"
        generic.mkdir()
        create_runtime(generic, "linux", "x86_64", extension="_native.so")
        create_agentscope(generic)
        run_verifier(generic, "--layout", "flat", "--os", "linux", "--arch", "x86_64")

        # METADATA and WHEEL are looked up by suffix independently; a wheel
        # with two top-level .dist-info directories is rejected by pip.
        split = root / "split-dist-info"
        split.mkdir()
        split_wheel = create_runtime(split, "windows", "x86_64")
        rename_members(
            split_wheel,
            "anolisa_tokenless-1.2.3.dist-info/WHEEL",
            "other-1.0.dist-info/WHEEL",
        )
        run_verifier(
            split,
            "--layout", "flat", "--os", "windows", "--arch", "x86_64",
            expect_success=False,
            expect_error="must contain exactly one top-level .dist-info directory",
        )

        # A second metadata directory without its own headers is just as
        # unusable: pip rejects the archive for having two .dist-info dirs.
        extra_dist_info = root / "extra-dist-info"
        extra_dist_info.mkdir()
        extra_wheel = create_runtime(extra_dist_info, "windows", "x86_64")
        with zipfile.ZipFile(extra_wheel, "a") as archive:
            add_member(archive, "other-1.0.dist-info/INSTALLER", b"pip\n")
        run_verifier(
            extra_dist_info,
            "--layout", "flat", "--os", "windows", "--arch", "x86_64",
            expect_success=False,
            expect_error="must contain exactly one top-level .dist-info directory",
        )

        # pip counts only top-level entries ending in .dist-info and requires
        # the directory to start with the normalized distribution name.
        wrong_name = root / "wrong-dist-info-name"
        wrong_name.mkdir()
        other_wheel = create_runtime(wrong_name, "windows", "x86_64")
        rename_members(
            other_wheel,
            "anolisa_tokenless-1.2.3.dist-info/",
            "other-1.0.dist-info/",
        )
        run_verifier(
            wrong_name,
            "--layout", "flat", "--os", "windows", "--arch", "x86_64",
            expect_success=False,
            expect_error="does not start with anolisa-tokenless: other-1.0.dist-info",
        )

        # Headers below a nested directory are not a top-level .dist-info dir.
        nested_only = root / "nested-only-dist-info"
        nested_only.mkdir()
        nested_wheel = create_runtime(nested_only, "windows", "x86_64")
        rename_members(
            nested_wheel,
            "anolisa_tokenless-1.2.3.dist-info/",
            "vendor/anolisa_tokenless-1.2.3.dist-info/",
        )
        run_verifier(
            nested_only,
            "--layout", "flat", "--os", "windows", "--arch", "x86_64",
            expect_success=False,
            expect_error="must contain exactly one top-level .dist-info directory, found []",
        )

        # A nested .dist-info directory in the payload is valid vendored
        # metadata and must not be counted as a second distribution.
        vendored = root / "vendored-dist-info"
        vendored.mkdir()
        create_runtime(vendored, "windows", "x86_64")
        with zipfile.ZipFile(next(vendored.glob("*.whl")), "a") as archive:
            add_member(
                archive,
                "anolisa_tokenless/_vendor/dep-1.0.dist-info/METADATA",
                b"Metadata-Version: 2.4\nName: dep\nVersion: 1.0\n\n",
            )
            add_member(
                archive,
                "anolisa_tokenless/_vendor/dep-1.0.dist-info/WHEEL",
                b"Wheel-Version: 1.0\nTag: py3-none-any\n\n",
            )
            add_member(archive, "anolisa_tokenless/_vendor/dep/__init__.py", b"")
        run_verifier(vendored, "--layout", "flat", "--os", "windows", "--arch", "x86_64")

        # The top-level directory must itself hold the headers; a nested copy
        # cannot satisfy pip's lookup of f"{directory}/WHEEL".
        top_level_without_headers = root / "top-level-without-headers"
        top_level_without_headers.mkdir()
        headers_wheel = create_runtime(top_level_without_headers, "windows", "x86_64")
        with zipfile.ZipFile(headers_wheel, "a") as archive:
            add_member(archive, "anolisa_tokenless-1.2.3.dist-info/RECORD", b"")
        rename_members(
            headers_wheel,
            "anolisa_tokenless-1.2.3.dist-info/METADATA",
            "vendor/anolisa_tokenless-1.2.3.dist-info/METADATA",
        )
        rename_members(
            headers_wheel,
            "anolisa_tokenless-1.2.3.dist-info/WHEEL",
            "vendor/anolisa_tokenless-1.2.3.dist-info/WHEEL",
        )
        run_verifier(
            top_level_without_headers,
            "--layout", "flat", "--os", "windows", "--arch", "x86_64",
            expect_success=False,
            expect_error="is missing wheel headers",
        )

        aggregate = root / "aggregate"
        aggregate.mkdir()
        populate_aggregate(aggregate)
        manifest = aggregate / "SHA256SUMS-python-wheels.txt"
        run_verifier(
            aggregate,
            "--layout",
            "aggregate",
            "--write-checksums",
            str(manifest),
        )
        run_verifier(
            aggregate,
            "--layout",
            "aggregate",
            "--checksum-file",
            str(manifest),
        )

        prerelease = root / "prerelease"
        prerelease.mkdir()
        python_prerelease = "1.2.4rc1"
        for os_name, architecture in PLATFORMS:
            create_runtime(prerelease, os_name, architecture, version=python_prerelease)
        create_agentscope(
            prerelease,
            version=python_prerelease,
            dependency_version="1.2.4-rc.1",
        )
        run_verifier(
            prerelease,
            "--layout",
            "aggregate",
            version="1.2.4-rc.1",
        )

        wrong_version = root / "wrong-version"
        wrong_version.mkdir()
        populate_aggregate(wrong_version)
        runtime = next(wrong_version.glob("anolisa_tokenless-*manylinux*x86_64.whl"))
        runtime.unlink()
        create_runtime(wrong_version, "linux", "x86_64", version="1.2.4")
        run_verifier(wrong_version, "--layout", "aggregate", expect_success=False)

        missing = root / "missing"
        shutil.copytree(aggregate, missing)
        next(missing.glob("*aarch64*.whl")).unlink()
        run_verifier(missing, "--layout", "aggregate", expect_success=False)

        missing_intel = root / "missing-intel"
        shutil.copytree(aggregate, missing_intel)
        next(missing_intel.glob("*macosx_11_0_x86_64.whl")).unlink()
        run_verifier(missing_intel, "--layout", "aggregate", expect_success=False)

        missing_windows = root / "missing-windows"
        shutil.copytree(aggregate, missing_windows)
        next(missing_windows.glob("*win_amd64.whl")).unlink()
        run_verifier(missing_windows, "--layout", "aggregate", expect_success=False)

        next(missing_intel.glob("*win_amd64.whl")).unlink()
        # Historical trees predate both the shared matrix and the linked RTK library.
        historical_source = root / "historical-source"
        source_manifest = historical_source / "src/tokenless/Cargo.toml"
        source_manifest.parent.mkdir(parents=True)
        source_manifest.write_text('[workspace]\nmembers = ["crates/tokenless-cli"]\n')
        historical = root / "historical"
        historical.mkdir()
        for os_name, architecture in (("linux", "x86_64"), ("linux", "aarch64"), ("macos", "aarch64")):
            create_runtime(historical, os_name, architecture, executables=("rtk",))
        create_agentscope(historical)
        run_verifier(
            historical,
            "--layout",
            "aggregate",
            "--tokenless-source-root",
            str(historical_source),
        )
        for wheels in (missing_intel, aggregate):
            run_verifier(
                wheels,
                "--layout",
                "aggregate",
                "--tokenless-source-root",
                str(historical_source),
                expect_success=False,
            )
        historical_flat = root / "historical-flat"
        historical_flat.mkdir()
        create_runtime(historical_flat, "macos", "aarch64", executables=("rtk",))
        flat_macos = ("--layout", "flat", "--os", "macos", "--arch", "aarch64")
        run_verifier(historical_flat, *flat_macos, expect_success=False)
        run_verifier(
            historical_flat, *flat_macos, "--tokenless-source-root", str(historical_source)
        )
        linked_source = root / "linked-source"
        source_manifest = linked_source / "src/tokenless/Cargo.toml"
        source_manifest.parent.mkdir(parents=True)
        source_manifest.write_text(
            '[workspace.dependencies]\nrtk = { path = "third_party/rtk" }\n'
        )
        run_verifier(
            historical_flat,
            *flat_macos,
            "--tokenless-source-root",
            str(linked_source),
            expect_success=False,
        )
        linked_flat = root / "linked-flat"
        linked_flat.mkdir()
        create_runtime(linked_flat, "macos", "aarch64")
        run_verifier(linked_flat, *flat_macos, "--tokenless-source-root", str(linked_source))

        duplicate = root / "duplicate"
        duplicate.mkdir()
        populate_aggregate(duplicate)
        next(duplicate.glob("*aarch64*.whl")).unlink()
        create_runtime(duplicate, "linux", "x86_64", platform="manylinux2014_x86_64")
        run_verifier(duplicate, "--layout", "aggregate", expect_success=False)

        macos_x86 = root / "macos-x86"
        macos_x86.mkdir()
        populate_aggregate(macos_x86)
        next(macos_x86.glob("*macosx_11_0_x86_64.whl")).unlink()
        create_runtime(
            macos_x86,
            "macos",
            "x86_64",
            platform="macosx_10_9_x86_64",
        )
        run_verifier(macos_x86, "--layout", "aggregate", expect_success=False)

        for architecture, wrong_architecture in (("x86_64", "aarch64"), ("aarch64", "x86_64")):
            bad_macos = root / f"bad-macos-{architecture}"
            bad_macos.mkdir()
            create_runtime(bad_macos, "macos", architecture, binary_architecture=wrong_architecture)
            run_verifier(
                bad_macos,
                "--layout",
                "flat",
                "--os",
                "macos",
                "--arch",
                architecture,
                expect_success=False,
            )

        bad_windows = root / "bad-windows"
        bad_windows.mkdir()
        create_runtime(bad_windows, "windows", "x86_64", binary_architecture="aarch64")
        run_verifier(bad_windows, "--layout", "flat", "--os", "windows", "--arch", "x86_64", expect_success=False)

        for os_name, executables in (
            ("windows", ("tokenless",)),
            ("macos", ("tokenless.exe",)),
            # A binary left over from the separate RTK layout is stale.
            ("macos", ("tokenless", "rtk")),
        ):
            wrong_executables = root / f"wrong-executables-{os_name}-{len(executables)}"
            wrong_executables.mkdir()
            create_runtime(wrong_executables, os_name, "x86_64", executables=executables)
            run_verifier(
                wrong_executables,
                "--layout",
                "flat",
                "--os",
                os_name,
                "--arch",
                "x86_64",
                expect_success=False,
            )

        bad_architecture = root / "bad-architecture"
        bad_architecture.mkdir()
        populate_aggregate(bad_architecture)
        runtime = next(bad_architecture.glob("*manylinux*x86_64.whl"))
        runtime.unlink()
        create_runtime(
            bad_architecture,
            "linux",
            "x86_64",
            binary_architecture="aarch64",
        )
        run_verifier(bad_architecture, "--layout", "aggregate", expect_success=False)

        manifest.write_text("0" * 64 + "  invalid.whl\n", encoding="utf-8")
        run_verifier(
            aggregate,
            "--layout",
            "aggregate",
            "--checksum-file",
            str(manifest),
            expect_success=False,
        )

    print("Tokenless wheel verifier tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
