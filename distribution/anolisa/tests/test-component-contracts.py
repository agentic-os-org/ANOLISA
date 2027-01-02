#!/usr/bin/env python3
"""Verify distribution ownership of RPM integration contracts without compiling."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import runpy
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = ROOT.parents[1]
COMPONENTS = (
    "cosh-ng",
    "sec-core",
    "agentsight",
    "tokenless",
    "skillfs",
    "ws-ckpt",
    "agent-memory",
)
REGISTRY = ROOT / "manifests/components"
SPECS = {
    "sec-core": "agent-sec-core/packaging/rpm/agent-sec-core.spec.v2.in",
    **{name: f"{name}/packaging/rpm/{name}.spec.in" for name in COMPONENTS if name != "sec-core"},
}
OLD_OWNERS = {
    "cosh-ng": "0.28.1",
    "agent-sec-cli": "1.1.2",
    "agentsight": "0.15.1",
    "tokenless": "0.9.2",
    "skillfs": "0.5.5",
    "ws-ckpt": "0.6.1",
    "agent-memory": "0.2.13",
}


def run(*args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=True, **kwargs)


def contract(component: str) -> dict:
    return tomllib.loads((REGISTRY / component / "component.toml").read_text())


def file_patterns(spec: str, *, builddir: Path | None = None) -> dict[str, list[str]]:
    """Read actual role inventories, excluding directory-only ownership entries."""
    name = re.search(r"^Name:\s+(\S+)", spec, re.M).group(1)
    macros = {
        "%{name}": name,
        "%{_datadir}": "/usr/share",
        "%{_bindir}": "/usr/bin",
        "%{_adapterdir_tokenless}": "/usr/share/anolisa/adapters/tokenless",
        "%{_extensiondir_tokenless}": "/usr/share/anolisa/extensions/tokenless",
    }
    inventories = {}
    for match in re.finditer(
        r"^%files(?: ([^\n]+))?\n(.*?)(?=^%(?:files|preun|postun|post|pre|changelog|package|description|install|build|prep)\b|\Z)",
        spec,
        re.M | re.S,
    ):
        args, body = match.groups()
        arguments = shlex.split(args or "")
        if "-f" in arguments:
            position = arguments.index("-f")
            if builddir is None or position + 1 == len(arguments):
                raise AssertionError("RPM generated file list requires its install build directory")
            body += "\n" + (builddir / arguments[position + 1]).read_text()
            del arguments[position : position + 2]
        if not arguments:
            package = name
        elif len(arguments) == 2 and arguments[0] == "-n":
            package = arguments[1]
        elif len(arguments) == 1:
            package = f"{name}-{arguments[0]}"
        else:
            raise AssertionError("Unexpected RPM file-list arguments: " + str(arguments))
        paths = []
        for line in body.splitlines():
            if line.startswith(("%dir", "%defattr", "%license", "%doc", "#")):
                continue
            line = re.sub(r"%(?:attr|config)\([^)]*\)\s*", "", line).strip()
            for macro, value in macros.items():
                line = line.replace(macro, value)
            if line.startswith("/"):
                paths.append(line)
        inventories[package] = paths
    return inventories


def anolisa_cli_binary() -> Path:
    """Build the real anolisa CLI so installer tests exercise actual behavior.

    The installer's repair path shells out to the CLI, so a stubbed binary
    hides every systemctl call the CLI itself issues; only the real binary
    can prove the repair enables nothing.
    """
    if shutil.which("cargo") is None:
        raise unittest.SkipTest("cargo unavailable to build the anolisa CLI")
    target = Path(os.environ.get("CARGO_TARGET_DIR") or (ROOT / "target"))
    subprocess.run(
        ["cargo", "build", "-p", "anolisa-cli", "--bin", "anolisa", "--locked"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    binary = target / "debug" / "anolisa"
    if not binary.exists():
        raise unittest.SkipTest("anolisa CLI binary not produced by cargo build")
    return binary


def mount_namespace_command() -> list[str] | None:
    """Return an unshare wrapper able to isolate system paths, if available."""
    namespace = ["unshare", "-m"] if os.geteuid() == 0 else ["unshare", "-Ur", "-m"]
    probe = subprocess.run([*namespace, "true"], capture_output=True)
    return namespace if probe.returncode == 0 else None


class ComponentContracts(unittest.TestCase):
    def test_registry_adapters_match_component_manifests(self) -> None:
        if not (REPOSITORY / "src").is_dir():
            self.skipTest("component sources are outside this standalone source archive")
        # Compare the shared adapter definitions before distribution adds RPM ownership.
        sources = {
            "agent-memory": "agent-memory/packaging/anolisa/raw/component.toml.in",
            "agentsight": "agentsight/packaging/anolisa/raw/component.toml",
            "cosh-ng": "cosh-ng/packaging/anolisa/raw/component.toml",
            "os-skills": "os-skills/component.toml",
            "sec-core": "agent-sec-core/packaging/anolisa/component.toml",
            "skillfs": "skillfs/packaging/anolisa/raw/component.toml",
            "tokenless": "tokenless/packaging/anolisa/component.toml.in",
            "ws-ckpt": "ws-ckpt/packaging/anolisa/raw/component.toml",
        }
        for component in (*COMPONENTS, "os-skills"):
            with self.subTest(component=component):
                path = REPOSITORY / "src" / sources[component]
                text = path.read_text(encoding="utf-8")
                source = tomllib.loads(text)
                adapters = contract(component).get("adapters", [])
                if component == "agentsight":
                    # DSH is supplied only by the optional agentsight-plugins RPM.
                    adapters = [a for a in adapters if a["framework"] != "dsh"]
                if component in {"agent-memory", "tokenless", "ws-ckpt"}:
                    for adapter in adapters:
                        self.assertEqual(set(adapter["backends"]), {"rpm"})
                    adapters = [
                        {key: value for key, value in adapter.items() if key != "backends"}
                        for adapter in adapters
                    ]
                if component == "sec-core":
                    # The registry expands the RPM data directory in resource roots.
                    for adapter in source["adapters"]:
                        rpm = adapter["backends"]["rpm"]
                        rpm["resource_root"] = rpm["resource_root"].replace(
                            "{datadir}", "/usr/share/anolisa"
                        )
                self.assertEqual(adapters, source.get("adapters", []))

    def test_os_skills_layout_has_no_adapter_bundle(self) -> None:
        files = contract("os-skills")["component"]["layout"]["files"]
        for entry in files:
            for key in ("source", "target"):
                self.assertNotIn("/adapters/os-skills/", entry[key])

    def test_registry_components_match_delivery_and_ownership_exclusion(self) -> None:
        sources = {
            "anolisa.spec.in": r"for component in ([^;]+); do",
            "scripts/install-anolisa.sh": r"COMPONENT_CONTRACTS=\(([^)]+)\)",
            "npm/scripts/contracts.js": r"export const COMPONENT_CONTRACTS = \[(.*?)\];",
            "crates/anolisa-core/src/manifest.rs": (
                r"pub const DISTRIBUTION_REGISTRY_COMPONENTS:.*?=\s*&?\[(.*?)\];"
            ),
        }
        for filename, pattern in sources.items():
            with self.subTest(source=filename):
                match = re.search(pattern, (ROOT / filename).read_text(), re.S)
                self.assertIsNotNone(match, f"missing registry component list: {filename}")
                names = shlex.split(match.group(1).replace(",", " "))
                self.assertEqual(sorted(names), sorted(COMPONENTS))

    def test_raw_layouts_leave_discovery_contracts_to_distribution(self) -> None:
        for component in COMPONENTS:
            source = "agent-sec-core" if component == "sec-core" else component
            paths = [REGISTRY / component / "component.toml"]
            paths.extend((REPOSITORY / "src" / source / "packaging/anolisa").rglob("*.toml*"))
            for path in paths:
                with self.subTest(component=component, path=path):
                    text = path.read_text().replace("@VERSION@", "1.0.0")
                    manifest = tomllib.loads(text)
                    files = manifest.get("component", {}).get("layout", {}).get("files", [])
                    self.assertNotIn(
                        f"{{datadir}}/components/{component}/component.toml",
                        [entry.get("target") for entry in files],
                    )
                    if files:
                        minimum = manifest["component"]["contract"]["min_anolisa_version"]
                        self.assertGreaterEqual(
                            tuple(map(int, minimum.split("."))),
                            (0, 3, 21),
                            "raw layouts without a registry require ANOLISA's delivery",
                        )

    def test_registry_components_are_reachable_through_identity_indexes(self) -> None:
        for filename in ("components.toml", "components-v2.toml"):
            index = tomllib.loads((ROOT / "manifests" / filename).read_text())
            rows = {row["name"]: row for row in index["components"]}
            for component in COMPONENTS:
                with self.subTest(index=filename, component=component):
                    package = contract(component)["backends"]["rpm"]["package"]
                    self.assertIn(component, rows)
                    self.assertIn(
                        {"kind": "rpm", "package": package},
                        [
                            {"kind": backend["kind"], "package": backend["package"]}
                            for backend in rows[component]["backends"]
                        ],
                    )

    def test_prebuilt_archive_stage_has_executable_sibling_data(self) -> None:
        script = (ROOT / "packaging/prebuilt/package.sh").read_text()
        body = script.split('STAGE="$WORK/stage"\n', 1)[1].split("ARTIFACT=", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            binaries = workspace / "binaries"
            binaries.mkdir()
            for name in ("anolisa", "anolisa-telemetry"):
                binary = binaries / name
                binary.write_text("#!/bin/sh\nexit 0\n")
                binary.chmod(0o755)
            stage = workspace / "stage"
            env = {
                **os.environ,
                "STAGE": str(stage),
                "OUTPUT_DIR": str(workspace / "output"),
                "BIN_DIR": str(binaries),
                "SOURCE_ROOT": str(ROOT),
            }
            run("bash", "-eu", "-c", body, env=env)
            self.assertEqual(
                {str(path.relative_to(stage)) for path in stage.rglob("*") if path.is_file()},
                {"bin/anolisa", "bin/anolisa-telemetry"}
                | {f"share/anolisa/components/{name}/component.toml" for name in COMPONENTS},
            )
            self.assertTrue(os.access(stage / "bin/anolisa", os.X_OK))

    def test_prebuilt_archive_stage_allows_cli_only_bins(self) -> None:
        # A bin dir without the telemetry worker stages a CLI-only tree:
        # the worker is optional packaging input, not a staging requirement.
        script = (ROOT / "packaging/prebuilt/package.sh").read_text()
        body = script.split('STAGE="$WORK/stage"\n', 1)[1].split("ARTIFACT=", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            binaries = workspace / "binaries"
            binaries.mkdir()
            binary = binaries / "anolisa"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            stage = workspace / "stage"
            env = {
                **os.environ,
                "STAGE": str(stage),
                "OUTPUT_DIR": str(workspace / "output"),
                "BIN_DIR": str(binaries),
                "SOURCE_ROOT": str(ROOT),
            }
            run("bash", "-eu", "-c", body, env=env)
            self.assertEqual(
                {str(path.relative_to(stage)) for path in stage.rglob("*") if path.is_file()},
                {"bin/anolisa"}
                | {f"share/anolisa/components/{name}/component.toml" for name in COMPONENTS},
            )
            self.assertTrue(os.access(stage / "bin/anolisa", os.X_OK))

    def test_installer_rejects_old_rpm_owners_before_promotion(self) -> None:
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            source = workspace / "source"
            shutil.copytree(ROOT / "manifests", source / "manifests")
            (source / "templates").mkdir()
            (source / "target/release").mkdir(parents=True)
            binary = source / "target/release/anolisa"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            prefix = workspace / "prefix"
            registry = prefix / "share/anolisa"
            old = registry / "components/tokenless/component.toml"
            old.parent.mkdir(parents=True)
            old.write_text("old RPM contract must survive\n")
            commands = workspace / "commands"
            commands.mkdir()
            rpm = commands / "rpm"
            rpm.write_text(
                '#!/bin/bash\nfor path in "$@"; do :; done\n'
                'if [ "$path" = "$OWNED_CONTRACT" ]; then printf "%s\\n" "$RPM_OWNER"; '
                "else exit 1; fi\n"
            )
            rpm.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{commands}:{os.environ['PATH']}",
                "ANOLISA_PREFIX": str(prefix),
                "OWNED_CONTRACT": str(old),
                "RPM_OWNER": "tokenless",
            }
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run(
                    "bash",
                    str(ROOT / "scripts/install-anolisa.sh"),
                    "--from-local",
                    str(source),
                    env=env,
                )
            self.assertIn("upgrade that package", failure.exception.stderr)
            self.assertEqual(old.read_text(), "old RPM contract must survive\n")
            self.assertFalse((prefix / "bin/anolisa").exists())

            detached = workspace / "detached/install-anolisa.sh"
            detached.parent.mkdir()
            shutil.copyfile(ROOT / "scripts/install-anolisa.sh", detached)
            bundle = workspace / "manifests.tar.gz"
            run("bash", str(ROOT / "scripts/package-manifests.sh"), str(bundle))
            env.update(
                {
                    "ANOLISA_BIN_URL": binary.as_uri(),
                    "ANOLISA_MANIFEST_BUNDLE_URL": bundle.as_uri(),
                    "ANOLISA_BIN_SHA256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                    "ANOLISA_MANIFEST_BUNDLE_SHA256": hashlib.sha256(
                        bundle.read_bytes()
                    ).hexdigest(),
                }
            )
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run("bash", str(detached), "--strict", env=env)
            self.assertIn("upgrade that package", failure.exception.stderr)
            self.assertEqual(old.read_text(), "old RPM contract must survive\n")
            self.assertFalse((prefix / "bin/anolisa").exists())

            # Removing an old payload does not relinquish its rpmdb ownership.
            old.unlink()
            for arguments in (
                [str(ROOT / "scripts/install-anolisa.sh"), "--from-local", str(source)],
                [str(detached), "--strict"],
            ):
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    run("bash", *arguments, env=env)
                self.assertIn("upgrade that package", failure.exception.stderr)
                self.assertFalse(old.exists())
                self.assertFalse((prefix / "bin/anolisa").exists())

            # Exercise the same preflight with a second, higher-priority registry
            # without creating files in the host's real /usr/share/anolisa.
            body = installer.split("preflight_component_contract_owners() {", 1)[1]
            body = body.split("\n}\n", 1)[0]
            helper = "preflight_component_contract_owners() {" + body + "\n}\n"
            helper = 'err() { printf "%s\\n" "$*" >&2; }\n' + helper
            helper += 'COMPONENT_CONTRACTS=(tokenless)\npreflight_component_contract_owners "$EMPTY" "$REGISTRY"\n'
            env.update({"EMPTY": str(workspace / "unused"), "REGISTRY": str(registry)})
            for owner in OLD_OWNERS:
                env["RPM_OWNER"] = owner
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    run("bash", "-eu", "-c", helper, env=env)
                self.assertIn(owner, failure.exception.stderr)
            env["RPM_OWNER"] = "anolisa"
            run("bash", "-eu", "-c", helper, env=env)
            self.assertIn(
                'preflight_component_contract_owners "$FINAL_DATADIR" /usr/share/anolisa', installer
            )

    def test_installer_worker_delivery_retirement_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            source = workspace / "source"
            shutil.copytree(ROOT / "manifests", source / "manifests")
            (source / "templates").mkdir()
            binaries = source / "target/release"
            binaries.mkdir(parents=True)
            for name in ("anolisa", "anolisa-telemetry"):
                (binaries / name).write_text(f"#!/bin/sh\n# {name}\nexit 0\n")
                (binaries / name).chmod(0o755)
            commands = workspace / "commands"
            commands.mkdir()
            (commands / "rpm").write_text("#!/bin/sh\nexit 1\n")
            (commands / "rpm").chmod(0o755)
            prefix = workspace / "prefix"
            env = {
                **os.environ,
                "PATH": f"{commands}:{os.environ['PATH']}",
                "ANOLISA_PREFIX": str(prefix),
                "ANOLISA_INSTALL_MODE": "user",
            }
            installer = str(ROOT / "scripts/install-anolisa.sh")
            run("bash", installer, "--from-local", str(source), env=env)
            worker = prefix / "bin/anolisa-telemetry"
            self.assertEqual(worker.read_bytes(), (binaries / worker.name).read_bytes())
            self.assertEqual(worker.stat().st_mode & 0o777, 0o755)
            original_worker = worker.read_bytes()
            (binaries / worker.name).unlink()
            run("bash", installer, "--from-local", str(source), "--dry-run", env=env)
            self.assertEqual(worker.read_bytes(), original_worker)
            run("bash", installer, "--from-local", str(source), env=env)
            self.assertFalse(worker.exists(), "CLI-only install must retire a stale worker")

            bundle = workspace / "manifests.tar.gz"
            run("bash", str(ROOT / "scripts/package-manifests.sh"), str(bundle))
            detached = workspace / "detached/install-anolisa.sh"
            detached.parent.mkdir()
            shutil.copyfile(installer, detached)
            worker_payload = workspace / "worker"
            worker_payload.write_bytes(original_worker)
            cli_archive = workspace / "cli.tar.gz"
            with tarfile.open(cli_archive, "w:gz") as archive:
                archive.add(binaries / "anolisa", arcname="bin/anolisa")
                archive.add(worker_payload, arcname="bin/anolisa-telemetry")
            env.update({
                "ANOLISA_BIN_URL": cli_archive.as_uri(),
                "ANOLISA_BIN_SHA256": hashlib.sha256(cli_archive.read_bytes()).hexdigest(),
                "ANOLISA_MANIFEST_BUNDLE_URL": bundle.as_uri(),
                "ANOLISA_MANIFEST_BUNDLE_SHA256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
            })
            run("bash", str(detached), "--strict", env=env)
            self.assertEqual(worker.read_bytes(), original_worker)
            env.update({
                "ANOLISA_BIN_URL": (binaries / "anolisa").as_uri(),
                "ANOLISA_BIN_SHA256": hashlib.sha256((binaries / "anolisa").read_bytes()).hexdigest(),
                "ANOLISA_TELEMETRY_BIN_URL": worker_payload.as_uri(),
                "ANOLISA_TELEMETRY_BIN_SHA256": "0" * 64,
            })
            old_cli = (prefix / "bin/anolisa").read_bytes()
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run("bash", str(detached), "--strict", env=env)
            self.assertIn("telemetry worker sha256 mismatch", failure.exception.stderr)
            self.assertEqual(worker.read_bytes(), original_worker)
            self.assertEqual((prefix / "bin/anolisa").read_bytes(), old_cli)
            env["ANOLISA_TELEMETRY_BIN_SHA256"] = hashlib.sha256(original_worker).hexdigest()
            run("bash", str(detached), "--strict", env=env)
            self.assertEqual(worker.read_bytes(), original_worker)
            del env["ANOLISA_TELEMETRY_BIN_SHA256"]
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run("bash", str(detached), env=env)
            self.assertIn("requires ANOLISA_TELEMETRY_BIN_SHA256", failure.exception.stderr)
            del env["ANOLISA_TELEMETRY_BIN_URL"]
            run("bash", str(detached), "--strict", env=env)
            self.assertFalse(worker.exists())
            # Promotion renames binaries through hidden mktemp siblings
            # (.name.XXXXXX) in bin/; none may survive a completed run,
            # including the worker-retirement path above.
            self.assertEqual(
                [p.name for p in (prefix / "bin").iterdir() if p.name.startswith(".")],
                [],
                "promotion left dot-file debris in bin/",
            )

            for unsafe in (False, True):
                with tarfile.open(cli_archive, "w:gz") as archive:
                    archive.add(binaries / "anolisa", arcname="bin/anolisa")
                    if unsafe:
                        link = tarfile.TarInfo("bin/anolisa-telemetry")
                        link.type = tarfile.SYMTYPE
                        link.linkname = "/etc/passwd"
                        archive.addfile(link)
                    else:
                        archive.add(binaries / "anolisa", arcname="other/anolisa")
                env["ANOLISA_BIN_URL"] = cli_archive.as_uri()
                env["ANOLISA_BIN_SHA256"] = hashlib.sha256(cli_archive.read_bytes()).hexdigest()
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    run("bash", str(detached), "--strict", env=env)
                # Assert the label, not just "unsafe": a hardcoded
                # manifest-bundle message would misattribute a CLI archive
                # failure to the manifest bundle URL.
                self.assertIn(
                    "CLI archive has unsafe entry types" if unsafe else "duplicate",
                    failure.exception.stderr,
                )
                self.assertEqual((prefix / "bin/anolisa").read_bytes(), old_cli)

    def test_installer_refresh_only_targets_its_active_service(self) -> None:
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        body = installer.split("refresh_running_telemetry() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            cli = workspace / "anolisa"
            cli.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\n')
            cli.chmod(0o755)
            calls = workspace / "calls"
            script = '''
warn() { printf '%s\\n' "$*" >&2; }
id() { printf '0\\n'; }
realpath_of() { printf '%s\\n' "$1"; }
systemctl() {
  if [ "$1" = is-active ]; then return "$ACTIVE_CODE"; fi
  printf '{ path=%s ; argv[]=... }\\n' "$UNIT_PATH"
}
refresh_running_telemetry() {''' + body + "\n}\nrefresh_running_telemetry\n"
            env = {
                **os.environ,
                "FINAL_BIN_DEST": str(cli),
                "ANOLISA_INSTALL_MODE": "system",
                "CALLS": str(calls),
                "ACTIVE_CODE": "0",
                "UNIT_PATH": str(cli),
            }
            run("bash", "-eu", "-c", script, env=env)
            self.assertIn("telemetry enable", calls.read_text())
            calls.unlink()
            for updates in ({"ACTIVE_CODE": "3"}, {"UNIT_PATH": "/other/anolisa"}, {"ANOLISA_INSTALL_MODE": "user"}):
                run("bash", "-eu", "-c", script, env={**env, **updates})
                self.assertFalse(calls.exists())

    def test_installer_repair_branch_is_write_only_by_construction(self) -> None:
        # Binary-free floor for environments without cargo or mount
        # namespaces: the stopped-service branch must rewrite the unit through
        # the write-only form and may not enable, start, or restart anything.
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        body = installer.split("refresh_running_telemetry() {", 1)[1].split("\n}\n", 1)[0]
        stopped = body.split("Service stopped or failed", 1)[1]
        self.assertIn("telemetry prepare --no-enable", stopped)
        self.assertIn("systemctl daemon-reload", stopped)
        for forbidden in (
            "systemctl enable",
            "systemctl start",
            "systemctl restart",
            "--install-mode system telemetry enable",
        ):
            self.assertNotIn(forbidden, stopped)

    def test_installer_retargets_a_dangling_worker_unit_when_inactive(self) -> None:
        # A CLI-only upgrade retires the sibling worker while the service is
        # stopped: the unit's ExecStart is repointed at the CLI through the
        # write-only repair (`prepare --no-enable` + daemon-reload) instead of
        # being left naming a deleted binary. The repair must never enable
        # the unit, so the real CLI drives the test — a stubbed binary would
        # hide the systemctl calls the CLI itself issues.
        namespace = mount_namespace_command()
        if namespace is None:
            self.skipTest("mount namespace isolation unavailable")
        real_cli = anolisa_cli_binary()
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        body = installer.split("refresh_running_telemetry() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            # The CLI runs from its own copy without a sibling worker, exactly
            # like a CLI-only upgrade that retired the worker.
            real = workspace / "bin" / "anolisa"
            real.parent.mkdir()
            shutil.copy2(real_cli, real)
            real.chmod(0o755)
            # The wrapper records the installer's invocation, then hands the
            # arguments to the real CLI; after the exec the CLI's current_exe
            # resolves to the copied binary.
            wrapper = workspace / "final-bin"
            wrapper.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\nexec "$REAL_CLI" "$@"\n'
            )
            wrapper.chmod(0o755)
            worker = workspace / "anolisa-telemetry"
            calls = workspace / "calls"
            systemctl_calls = workspace / "systemctl-calls"
            unit_out = workspace / "unit-out"
            fake_bin = workspace / "fake-bin"
            fake_bin.mkdir()
            # Every systemctl invocation is recorded, from the installer body
            # and from the real CLI alike, so an enable cannot pass unnoticed.
            fake_systemctl = fake_bin / "systemctl"
            fake_systemctl.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS"\n'
                'case "$1" in\n'
                '  is-active) exit "$ACTIVE_CODE";;\n'
                '  show) printf "{ path=%s ; argv[]=... }\\n" "$UNIT_PATH";;\n'
                'esac\n'
                'exit 0\n'
            )
            fake_systemctl.chmod(0o755)
            script = (
                '# tmpfs over every path a prepare form can touch, so the real '
                'CLI writes nowhere the host cares about.\n'
                'for d in /etc/anolisa /var/log/anolisa /var/lib/anolisa '
                '/usr/local/lib/systemd/system /etc/logrotate.d; do\n'
                '  mkdir -p "$d" 2>/dev/null || true\n'
                '  mount -t tmpfs tmpfs "$d" || exit 77\n'
                'done\n'
                'export PATH="' + str(fake_bin) + ':$PATH"\n'
                'warn() { printf \'%s\\n\' "$*" >&2; }\n'
                'realpath_of() { printf \'%s\\n\' "$1"; }\n'
                'refresh_running_telemetry() {'
                + body
                + "\n}\n"
                  "refresh_running_telemetry\n"
                  "cat /usr/local/lib/systemd/system/anolisa-telemetry.service "
                  "> \"$UNIT_OUT\" 2>/dev/null || true\n"
            )
            env = {
                **os.environ,
                "FINAL_BIN_DEST": str(wrapper),
                "REAL_CLI": str(real),
                "ANOLISA_INSTALL_MODE": "system",
                "CALLS": str(calls),
                "SYSTEMCTL_CALLS": str(systemctl_calls),
                "UNIT_OUT": str(unit_out),
                "ACTIVE_CODE": "3",
                "UNIT_PATH": str(worker),
            }
            result = subprocess.run(
                [*namespace, "bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env=env,
            )
            if result.returncode == 77:
                self.skipTest("system paths not mountable in this environment")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                calls.read_text(),
                "--install-mode system telemetry prepare --no-enable\n",
            )
            # The full sequence across the repair: an activity probe, an
            # ownership probe, and the manager reload — no enable, no start,
            # no restart, from either the installer or the real CLI.
            self.assertEqual(
                systemctl_calls.read_text().splitlines(),
                [
                    "is-active --quiet anolisa-telemetry.service",
                    "show anolisa-telemetry.service --property=ExecStart --value",
                    "daemon-reload",
                ],
            )
            # The rewritten unit routes the resident verbs through the CLI's
            # hidden telemetry subcommand, since the worker is gone.
            self.assertIn(f'ExecStart="{real}" telemetry upload --loop', unit_out.read_text())
            # The unit names the CLI rather than the retired worker, the
            # install is user-mode, or the worker is still present (a normal
            # stopped dual-binary install): nothing to repair, and the real
            # CLI is never invoked.
            for updates in (
                {"UNIT_PATH": str(wrapper)},
                {"ANOLISA_INSTALL_MODE": "user"},
            ):
                calls.unlink(missing_ok=True)
                systemctl_calls.unlink(missing_ok=True)
                result = subprocess.run(
                    [*namespace, "bash", "-eu", "-c", script],
                    text=True,
                    capture_output=True,
                    env={**env, **updates},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(calls.exists())
                self.assertNotIn(
                    "daemon-reload",
                    systemctl_calls.read_text() if systemctl_calls.exists() else "",
                )
            systemctl_calls.unlink(missing_ok=True)
            worker.write_text("#!/bin/sh\n")
            result = subprocess.run(
                [*namespace, "bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(calls.exists())
            self.assertNotIn(
                "daemon-reload",
                systemctl_calls.read_text() if systemctl_calls.exists() else "",
            )

    def test_installer_repairs_a_stopped_unit_before_retiring_the_worker_by_construction(self) -> None:
        # Binary-free floor: a CLI-only promotion must repoint a stopped
        # service's unit with the outgoing CLI before the worker is retired,
        # through the write-only form only.
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        self.assertIn("retire_worker_unit_reference() {", installer)
        retire = installer.split("retire_worker_unit_reference() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("telemetry prepare --no-enable", retire)
        self.assertIn("systemctl daemon-reload", retire)
        for forbidden in (
            "systemctl enable",
            "systemctl start",
            "systemctl restart",
            "--install-mode system telemetry enable",
        ):
            self.assertNotIn(forbidden, retire)
        # The repair runs inside promotion, before any staged binary replaces
        # the installed CLI: it is the outgoing CLI that must be asked.
        promote = installer.split("promote_to_prefix() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(
            promote.index("retire_worker_unit_reference\n"),
            promote.index("for entry in bin share"),
        )
        # A failed repair puts the worker back; the retirement branch must
        # then leave it in place instead of recreating the dangling unit.
        self.assertIn('[ -n "$KEEP_INSTALLED_WORKER" ]', promote)

    def test_installer_promotion_honours_the_keep_worker_flag(self) -> None:
        # Drives the bin/ branch of promote_to_prefix itself, not a helper: a
        # failed pre-promotion repair puts the worker back and sets
        # KEEP_INSTALLED_WORKER, and the branch must then leave it installed
        # instead of moving it into the staging tree that cleanup deletes.
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        promote = installer.split("promote_to_prefix() {", 1)[1].split("\n}\n", 1)[0]
        # The bin/ branch of the chmod/retirement section (the last of the
        # two `entry = bin` tests) ends at the `else` introducing share/.
        branch_start = promote.rindex('if [ "$entry" = "bin" ]; then\n')
        branch_end = promote.rfind("else", 0, promote.index("# Component resources can share"))
        branch = promote[branch_start:branch_end]
        script = (
            "warn() { printf '%s\\n' \"$*\" >&2; }\n"
            "err() { printf '%s\\n' \"$*\" >&2; return 1; }\n"
            "promote_bin_branch() {\n"
            "entry=bin\n"
            + branch
            + "\nfi\n}\n"
            "promote_bin_branch\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            staging = workspace / "staging"
            (staging / "bin").mkdir(parents=True)
            bin_dir = workspace / "prefix/bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "anolisa").write_text("#!/bin/sh\n")
            worker = bin_dir / "anolisa-telemetry"
            env = {
                **os.environ,
                "FINAL_BIN_DIR": str(bin_dir),
                "FINAL_BIN_DEST": str(bin_dir / "anolisa"),
                "BIN_DIR": str(staging / "bin"),
                "STAGING_ROOT": str(staging),
            }
            worker.write_text("#!/bin/sh\n")
            result = subprocess.run(
                ["bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env={**env, "KEEP_INSTALLED_WORKER": "1"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(worker.exists(), "keep flag did not stop the retirement move")
            self.assertFalse((staging / ".old-telemetry").exists())

            result = subprocess.run(
                ["bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env={**env, "KEEP_INSTALLED_WORKER": ""},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(worker.exists())
            self.assertEqual((staging / ".old-telemetry").read_text(), "#!/bin/sh\n")

            worker.mkdir()
            result = subprocess.run(
                ["bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env={**env, "KEEP_INSTALLED_WORKER": ""},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(worker.is_dir())

    def test_installer_repoints_a_stopped_unit_before_retiring_the_worker(self) -> None:
        # Rollback: a CLI-only payload replaces a PR-era CLI (which wrote a
        # worker unit) with a build that rejects `--no-enable`. The unit is
        # repointed by the OUTGOING CLI before the worker leaves bin/, so the
        # post-install repair never needs the replacement's flags. When the
        # repair fails the worker is restored instead of left dangling.
        namespace = mount_namespace_command()
        if namespace is None:
            self.skipTest("mount namespace isolation unavailable")
        real_cli = anolisa_cli_binary()
        installer = (ROOT / "scripts/install-anolisa.sh").read_text()
        retire_body = installer.split("retire_worker_unit_reference() {", 1)[1].split("\n}\n", 1)[0]
        refresh_body = installer.split("refresh_running_telemetry() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            # The installed layout before promotion: a PR-era CLI with its
            # sibling worker, which the unit's ExecStart names.
            bin_dir = workspace / "bin"
            bin_dir.mkdir()
            real = bin_dir / "anolisa"
            shutil.copy2(real_cli, real)
            real.chmod(0o755)
            worker = bin_dir / "anolisa-telemetry"
            worker.write_text("#!/bin/sh\nexit 0\n")
            worker.chmod(0o755)
            staging = workspace / "staging"
            (staging / "bin").mkdir(parents=True)
            # The outgoing CLI wrapper records the installer's invocation
            # and then hands over to the real PR-era CLI copy in bin/. It sits
            # in bin/ too: the worker path is derived from the CLI's directory.
            wrapper = bin_dir / "outgoing-cli"
            wrapper.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\nexec "$REAL_CLI" "$@"\n'
            )
            wrapper.chmod(0o755)
            # A pre-PR replacement build: rejects the write-only flag.
            rollback_cli = workspace / "rollback-cli"
            rollback_cli.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" >> "$ROLLBACK_CALLS"\n'
                'echo "unexpected argument \'--no-enable\' found" >&2\nexit 2\n'
            )
            rollback_cli.chmod(0o755)
            calls = workspace / "calls"
            systemctl_calls = workspace / "systemctl-calls"
            unit_out = workspace / "unit-out"
            keep_out = workspace / "keep-out"
            rollback_calls = workspace / "rollback-calls"
            fake_bin = workspace / "fake-bin"
            fake_bin.mkdir()
            fake_systemctl = fake_bin / "systemctl"
            fake_systemctl.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS"\n'
                'case "$1" in\n'
                '  is-active) exit "$ACTIVE_CODE";;\n'
                '  show) printf "{ path=%s ; argv[]=... }\\n" "$UNIT_PATH";;\n'
                'esac\n'
                'exit 0\n'
            )
            fake_systemctl.chmod(0o755)
            script = (
                '# tmpfs over every path a prepare form can touch, so the real '
                'CLI writes nowhere the host cares about.\n'
                'for d in /etc/anolisa /var/log/anolisa /var/lib/anolisa '
                '/usr/local/lib/systemd/system /etc/logrotate.d; do\n'
                '  mkdir -p "$d" 2>/dev/null || true\n'
                '  mount -t tmpfs tmpfs "$d" || exit 77\n'
                'done\n'
                'export PATH="' + str(fake_bin) + ':$PATH"\n'
                'warn() { printf \'%s\\n\' "$*" >&2; }\n'
                'realpath_of() { printf \'%s\\n\' "$1"; }\n'
                'retire_worker_unit_reference() {' + retire_body + '\n}\n'
                'refresh_running_telemetry() {' + refresh_body + '\n}\n'
                'STAGING_ROOT="$STAGING" FINAL_BIN_DIR="$BIN_DIR" '
                'KEEP_INSTALLED_WORKER=""\n'
                'retire_worker_unit_reference\n'
                'printf \'%s\' "$KEEP_INSTALLED_WORKER" > "$KEEP_OUT"\n'
                'cat /usr/local/lib/systemd/system/anolisa-telemetry.service '
                '> "$UNIT_OUT" 2>/dev/null || true\n'
                # The post-install repair then runs against whatever CLI the
                # promotion installed — here the flag-rejecting rollback build.
                'FINAL_BIN_DEST="$ROLLBACK_CLI" refresh_running_telemetry\n'
            )
            env = {
                **os.environ,
                "STAGING": str(staging),
                "BIN_DIR": str(bin_dir),
                "FINAL_BIN_DEST": str(wrapper),
                "REAL_CLI": str(real),
                "ROLLBACK_CLI": str(rollback_cli),
                "ANOLISA_INSTALL_MODE": "system",
                "CALLS": str(calls),
                "SYSTEMCTL_CALLS": str(systemctl_calls),
                "UNIT_OUT": str(unit_out),
                "KEEP_OUT": str(keep_out),
                "ROLLBACK_CALLS": str(rollback_calls),
                "ACTIVE_CODE": "3",
                "UNIT_PATH": str(worker),
            }
            result = subprocess.run(
                [*namespace, "bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env=env,
            )
            if result.returncode == 77:
                self.skipTest("system paths not mountable in this environment")
            self.assertEqual(result.returncode, 0, result.stderr)
            # The outgoing CLI performed the write-only repair; the worker is
            # retired and the unit routes through the CLI's hidden subcommand.
            self.assertEqual(
                calls.read_text(),
                "--install-mode system telemetry prepare --no-enable\n",
            )
            self.assertFalse(worker.exists())
            self.assertTrue((staging / ".old-telemetry").exists())
            self.assertEqual(keep_out.read_text(), "")
            self.assertEqual(
                systemctl_calls.read_text().splitlines(),
                [
                    "is-active --quiet anolisa-telemetry.service",
                    "show anolisa-telemetry.service --property=ExecStart --value",
                    "daemon-reload",
                    "is-active --quiet anolisa-telemetry.service",
                    "show anolisa-telemetry.service --property=ExecStart --value",
                ],
            )
            self.assertIn(f'ExecStart="{real}" telemetry upload --loop', unit_out.read_text())
            # The rollback build is never asked for a flag it does not have.
            self.assertFalse(rollback_calls.exists())

            # Repair failure: the outgoing CLI rejects the flag, so the worker
            # goes back and promotion keeps it instead of leaving a dangling
            # unit; the manager is not reloaded onto a stale reference.
            worker.write_text("#!/bin/sh\nexit 0\n")
            worker.chmod(0o755)
            (staging / ".old-telemetry").unlink()
            calls.unlink()
            systemctl_calls.unlink()
            failing_cli = bin_dir / "failing-cli"
            failing_cli.write_text(
                '#!/bin/sh\nprintf "%s\\n" "$*" > "$CALLS"\n'
                'echo "unexpected argument \'--no-enable\' found" >&2\nexit 2\n'
            )
            failing_cli.chmod(0o755)
            result = subprocess.run(
                [*namespace, "bash", "-eu", "-c", script],
                text=True,
                capture_output=True,
                env={**env, "FINAL_BIN_DEST": str(failing_cli), "CALLS": str(calls)},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(worker.exists(), "failed repair must restore the worker")
            self.assertFalse((staging / ".old-telemetry").exists())
            self.assertEqual(keep_out.read_text(), "1")
            self.assertIn("kept because its unit could not be repointed", result.stderr)
            self.assertNotIn("daemon-reload", systemctl_calls.read_text())

    def test_contracts_keep_complete_layout_and_current_adapter_roles(self) -> None:
        for component in COMPONENTS:
            with self.subTest(component=component):
                data = contract(component)
                self.assertEqual(data["component"]["name"], component)
                self.assertTrue(data["component"]["layout"]["files"])
                self.assertIn("health_check", data["component"])
                self.assertNotIn("@VERSION@", (REGISTRY / component / "component.toml").read_text())
        adapters = contract("tokenless")["adapters"]
        self.assertEqual(len(adapters), 11)
        self.assertTrue({"dsh", "opencode"}.issubset({item["framework"] for item in adapters}))
        self.assertEqual(
            {item["framework"] for item in contract("sec-core")["adapters"]},
            {"openclaw", "hermes", "codex", "qoder", "qwencode", "cosh"},
        )
        self.assertEqual(contract("agentsight")["adapters"][0]["framework"], "dsh")

    def test_adapter_bundle_files_are_owned_by_declared_rpm_roles(self) -> None:
        if not (REPOSITORY / "src/tokenless").is_dir():
            self.skipTest("component RPM sources are outside this standalone source archive")
        for component in COMPONENTS:
            data = contract(component)
            spec = (REPOSITORY / "src" / SPECS[component]).read_text()
            if component == "tokenless":
                fixture = runpy.run_path(str(REPOSITORY / "src/tokenless/tests/test_rpm_split.py"))[
                    "install_fixture"
                ]
                with tempfile.TemporaryDirectory(prefix="rpm-contract-") as temporary:
                    builddir, _, _ = fixture(Path(temporary), spec)
                    inventories = file_patterns(spec, builddir=builddir)
            else:
                inventories = file_patterns(spec)
            health_binary = data["component"]["health_check"]["binary"]
            self.assertTrue(health_binary.startswith("{bindir}/"))
            # The RPM inventory fixture uses /usr/bin; ANOLISA's runtime
            # layout expands {bindir} according to its own install mode.
            rpm_binary = health_binary.replace("{bindir}", "/usr/bin", 1)
            self.assertTrue(any(rpm_binary in paths for paths in inventories.values()), rpm_binary)
            for adapter in data.get("adapters", []):
                with self.subTest(component=component, framework=adapter["framework"]):
                    rpm = adapter["backends"]["rpm"]
                    self.assertTrue(rpm["resource_root"].startswith("/"))
                    self.assertNotIn("{datadir}", rpm["resource_root"])
                    packages = rpm["managed_packages"]
                    self.assertTrue(
                        packages, "compatibility metadata alone cannot supply plugin files"
                    )
                    for package in packages:
                        self.assertIn(package, inventories)
                    root = rpm["resource_root"]
                    root = root.replace("{datadir}", "/usr/share/anolisa").replace(
                        "{component}", component
                    )
                    entry = adapter.get("bundle", {}).get("entry", "")
                    bundle = f"{root.rstrip('/')}/{entry}".rstrip("/")
                    owners = {
                        package
                        for package, paths in inventories.items()
                        if any(
                            fnmatch.fnmatch(bundle, path)
                            or bundle.startswith(path.rstrip("/") + "/")
                            for path in paths
                        )
                    }
                    self.assertTrue(owners.intersection(packages), (bundle, owners, packages))
                    self.assertNotIn(
                        data.get("backends", {}).get("rpm", {}).get("package", component), owners
                    )

    def test_rpm_installs_registry_without_component_payloads(self) -> None:
        spec = (ROOT / "anolisa.spec.in").read_text()
        for package, evr in OLD_OWNERS.items():
            self.assertRegex(spec, rf"(?m)^Conflicts:\s+{package} < {re.escape(evr)}$")
        self.assertNotRegex(
            spec.split("%description", 1)[0], r"(?m)^Requires:\s+(?:cosh-ng|tokenless|agent-sec)"
        )
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            buildroot = Path(temporary) / "rpmroot"
            shutil.copytree(ROOT / "manifests", source / "manifests")
            (source / "target/release").mkdir(parents=True)
            binary = source / "target/release/anolisa"
            binary.write_text("#!/bin/sh\nexit 0\n")
            worker = source / "target/release/anolisa-telemetry"
            worker.write_text("#!/bin/sh\nexit 0\n")
            body = spec.split("%install\n", 1)[1].split("\n%files", 1)[0]
            for macro, value in {
                "buildroot": str(buildroot),
                "_bindir": "/usr/bin",
                "_sysconfdir": "/etc",
                "_datadir_anolisa": "/usr/share/anolisa",
            }.items():
                body = body.replace(f"%{{{macro}}}", value)
            run("bash", "-eu", "-c", body, cwd=source)
            files = {
                str(path.relative_to(buildroot)) for path in buildroot.rglob("*") if path.is_file()
            }
            expected = {
                f"usr/share/anolisa/components/{name}/component.toml" for name in COMPONENTS
            }
            self.assertEqual(
                files,
                expected
                | {"usr/bin/anolisa", "usr/bin/anolisa-telemetry", "etc/anolisa/repo.toml"},
            )
            for name in COMPONENTS:
                self.assertEqual(
                    (
                        buildroot / f"usr/share/anolisa/components/{name}/component.toml"
                    ).read_bytes(),
                    (REGISTRY / name / "component.toml").read_bytes(),
                )

    def test_local_and_url_bundle_install_the_same_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            source = workspace / "source"
            shutil.copytree(ROOT / "manifests", source / "manifests")
            (source / "templates").mkdir()
            (source / "target/release").mkdir(parents=True)
            binary = source / "target/release/anolisa"
            binary.write_text("#!/bin/sh\nexit 0\n")
            binary.chmod(0o755)
            local = workspace / "local"
            commands = workspace / "commands"
            commands.mkdir()
            (commands / "rpm").write_text("#!/bin/sh\nexit 1\n")
            (commands / "rpm").chmod(0o755)
            env = {**os.environ, "ANOLISA_PREFIX": str(local),
                   "ANOLISA_INSTALL_MODE": "user",
                   "PATH": f"{commands}:{os.environ['PATH']}"}
            run(
                "bash",
                str(ROOT / "scripts/install-anolisa.sh"),
                "--from-local",
                str(source),
                env=env,
            )
            bundle = workspace / "manifests.tar.gz"
            run("bash", str(ROOT / "scripts/package-manifests.sh"), str(bundle))
            with tarfile.open(bundle) as archive:
                metadata = {name for name in archive.getnames() if name.endswith("/component.toml")}
            self.assertEqual(
                metadata, {f"manifests/components/{name}/component.toml" for name in COMPONENTS}
            )
            detached = workspace / "detached/install-anolisa.sh"
            detached.parent.mkdir()
            shutil.copyfile(ROOT / "scripts/install-anolisa.sh", detached)
            remote = workspace / "url"
            env.update(
                {
                    "ANOLISA_PREFIX": str(remote),
                    "ANOLISA_BIN_URL": binary.as_uri(),
                    "ANOLISA_MANIFEST_BUNDLE_URL": bundle.as_uri(),
                    "ANOLISA_BIN_SHA256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                    "ANOLISA_MANIFEST_BUNDLE_SHA256": hashlib.sha256(
                        bundle.read_bytes()
                    ).hexdigest(),
                }
            )
            run("bash", str(detached), "--strict", env=env)
            for name in COMPONENTS:
                member = Path(f"share/anolisa/components/{name}/component.toml")
                self.assertEqual((local / member).read_bytes(), (remote / member).read_bytes())
            self.assertFalse((remote / "share/anolisa/manifests/components").exists())
            (source / "manifests/components/sec-core/component.toml").unlink()
            missing = workspace / "missing"
            env["ANOLISA_PREFIX"] = str(missing)
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run(
                    "bash",
                    str(ROOT / "scripts/install-anolisa.sh"),
                    "--from-local",
                    str(source),
                    env=env,
                )
            self.assertIn("distribution integration contract missing", failure.exception.stderr)
            self.assertFalse(missing.exists(), "incomplete metadata must fail before promotion")


if __name__ == "__main__":
    unittest.main()
