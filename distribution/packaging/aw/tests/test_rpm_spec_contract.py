"""Verify AW RPM spec macro floors, custom prefix ownership and rpm-build.sh wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[0]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import Cancellation
import sdk_candidate
from test_rpm_source import REPO_ROOT, RPM_BUILD_SCRIPT, SPEC_TEMPLATE, RpmSourceFixture


class SpecContractAndVerifierTests(RpmSourceFixture):
    def test_spec_min_rust_matches_pinned_toolchain_and_enforces_floor(self) -> None:
        spec_text = SPEC_TEMPLATE.read_text(encoding="utf-8")
        pinned = re.search(
            r'^channel\s*=\s*"([^"]+)"',
            (REPO_ROOT / "src/aw/rust-toolchain.toml").read_text(encoding="utf-8"),
            re.MULTILINE,
        ).group(1)
        spec_min = re.search(
            r"%\{!\?aw_min_rust:%global aw_min_rust ([^}]+)\}", spec_text
        ).group(1)
        self.assertEqual(spec_min, pinned)

        helper = spec_text.split("check_min_semver() {\n", 1)[1].split("\n}\n", 1)[0]
        check_fn = f"set -eu\ncheck_min_semver() {{\n{helper}\n}}\n"
        self.assertEqual(
            subprocess.run(
                ["/bin/sh", "-c", check_fn + f'check_min_semver cargo "{pinned}" "{pinned}"'],
                capture_output=True,
            ).returncode,
            0,
        )
        self.assertNotEqual(
            subprocess.run(
                ["/bin/sh", "-c", check_fn + f'check_min_semver cargo "{pinned}" "1.93.1"'],
                capture_output=True,
            ).returncode,
            0,
        )

    def test_custom_prefix_and_namespace_parent_dir_ownership_and_verifier(self) -> None:
        spec_text = SPEC_TEMPLATE.read_text(encoding="utf-8")
        dir_block = spec_text.split(": > aw-core-dirs.files\n", 1)[1].split(
            "\n\n%check\n", 1
        )[0]

        def compute_owned_dirs(prefix: str, namespace: str) -> list[str]:
            ns_path = f"{namespace}/" if namespace else ""
            work = self.root / f"dirs-{prefix.strip('/').replace('/', '_')}-{namespace or 'none'}"
            (work / "br").mkdir(parents=True)
            expanded = (
                ": > aw-core-dirs.files\n"
                + dir_block.replace("%%dir", "%dir")
                .replace("%{buildroot}", str(work / "br"))
                .replace("%{_prefix}", "/usr")
                .replace("%{_bindir}", "/usr/bin")
                .replace("%{_libexecdir}", "/usr/libexec")
                .replace("%{_datadir}", "/usr/share")
                .replace("%{_docdir}", "/usr/share/doc")
                .replace("%{aw_bindir}", f"{prefix}/bin")
                .replace("%{aw_libexecdir}", f"{prefix}/libexec/{ns_path}aw")
                .replace("%{aw_datadir}", f"{prefix}/share/{ns_path}aw")
                .replace("%{aw_docroot}", f"{prefix}/share/{ns_path}doc")
            )
            subprocess.run(["/bin/sh", "-eu", "-c", expanded], cwd=work, check=True)
            return (work / "aw-core-dirs.files").read_text(encoding="utf-8").splitlines()

        self.assertEqual(compute_owned_dirs("/usr", ""), ["%dir /usr/share/aw"])
        self.assertEqual(
            compute_owned_dirs("/usr", "customns"),
            [
                "%dir /usr/libexec/customns",
                "%dir /usr/share/customns",
                "%dir /usr/share/customns/doc",
                "%dir /usr/share/customns/aw",
            ],
        )
        self.assertEqual(
            compute_owned_dirs("/opt/team/aw", "customns"),
            [
                "%dir /opt/team",
                "%dir /opt/team/aw",
                "%dir /opt/team/aw/bin",
                "%dir /opt/team/aw/libexec",
                "%dir /opt/team/aw/libexec/customns",
                "%dir /opt/team/aw/share",
                "%dir /opt/team/aw/share/customns",
                "%dir /opt/team/aw/share/customns/doc",
                "%dir /opt/team/aw/share/customns/aw",
            ],
        )

        if shutil.which("cpio") is None:
            return
        fake_rpm = self.tools / "rpm"
        fake_rpm.write_text(
            f"#!{sys.executable}\nimport pathlib, sys\n"
            "print(pathlib.Path(sys.argv[-1]).stem + '\\t0.2.4\\t1\\tx86_64', end='')\n",
            encoding="utf-8",
        )
        fake_rpm.chmod(0o755)
        fake_rpm2cpio = self.tools / "rpm2cpio"
        fake_rpm2cpio.write_text('#!/bin/sh\ncat -- "$1"\n', encoding="utf-8")
        fake_rpm2cpio.chmod(0o755)

        commit = "a" * 40
        with mock.patch.dict(os.environ, {"PATH": f"{self.tools}:{os.environ['PATH']}"}):
            records = []
            for pkg in sorted(sdk_candidate.PACKAGES):
                stage = self.root / f"cpio-{pkg}"
                rel = f"opt/team/aw/share/customns/doc/{pkg}/source.json"
                target = stage / rel
                target.parent.mkdir(parents=True)
                target.write_text(json.dumps({"commit": commit}), encoding="utf-8")
                blob = subprocess.run(
                    ["cpio", "--quiet", "-o", "-H", "newc"],
                    cwd=stage,
                    input=(rel + "\n").encode("utf-8"),
                    capture_output=True,
                    check=True,
                ).stdout
                rpm_file = self.root / f"{pkg}.rpm"
                rpm_file.write_bytes(blob)
                rec = sdk_candidate.rpm_declaration(rpm_file, Cancellation())
                self.assertEqual(rec["doc_root"], "/opt/team/aw/share/customns/doc")
                records.append(rec)
            sdk_candidate.check_rpm_set(records, commit)
            with self.assertRaisesRegex(ValueError, "documentation roots must match"):
                sdk_candidate.check_rpm_set(
                    [dict(records[0], doc_root="/usr/share/doc"), *records[1:]], commit
                )

    def test_spec_check_script_and_rpm_build_script_candidate_isolation(self) -> None:
        spec_text = SPEC_TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("%global _build_id_links none", spec_text)
        self.assertNotIn("ExclusiveArch:", spec_text)
        self.assertIn("Requires:       %{name}%{?_isa} = %{version}-%{release}", spec_text)
        self.assertIn('AWPRJ="%{?aw_namespace}"', spec_text)

        check_body = spec_text.split("\n%check\n", 1)[1].split("\n%files", 1)[0]
        buildroot = self.root / "buildroot"
        workdir = self.root / "buildwork"
        (workdir / "sdk").mkdir(parents=True)
        providers = sdk_candidate.parse_spec_bundled_providers(spec_text)
        self.assertIn(("ws-ckpt", "ws-ckpt"), providers)
        script = (
            check_body.replace("%{buildroot}", str(buildroot))
            .replace("%{aw_bindir}", "/usr/bin")
            .replace("%{aw_libexecdir}", "/usr/libexec/aw")
            .replace("%{aw_datadir}", "/usr/share/aw")
            .replace("%{aw_docroot}", "/usr/share/doc")
            .replace("%{aw_bundled_providers}", " ".join(f"{d}:{r}" for d, r in providers))
            .replace("%{name}", "aw")
            .replace("%{version}", "0.2.4")
        )
        aw_bin = buildroot / "usr/bin/aw"
        aw_bin.parent.mkdir(parents=True)
        aw_bin.write_text(
            '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "aw 0.2.4"; exit 0; fi\n'
            'if [ "$1" = "config" ] && [ "$2" = "validate" ]; then test -f "$4"; exit $?; fi\n'
            "exit 1\n",
            encoding="utf-8",
        )
        aw_bin.chmod(0o755)
        capabilities = {
            "config": {"version": 1, "properties": {"version": "0.2.4"}},
            "version": "0.2.4",
        }
        for _, role in providers:
            pbin = buildroot / f"usr/libexec/aw/providers/{role}/aw-provider-{role}"
            pbin.parent.mkdir(parents=True)
            pbin.write_text('#!/bin/sh\n[ "$1" = "--help" ]\n', encoding="utf-8")
            pbin.chmod(0o755)
            cfg = buildroot / f"usr/share/aw/providers/{role}/examples/aw.yaml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("version: 1\n", encoding="utf-8")
            (cfg.parent.parent / "capabilities.json").write_text(
                json.dumps(capabilities), encoding="utf-8"
            )
        for pkg in sdk_candidate.parse_spec_packages(spec_text):
            ddir = buildroot / "usr/share/doc" / pkg
            ddir.mkdir(parents=True)
            for meta in ("source.json", "LICENSE", "NOTICE"):
                (ddir / meta).write_text("ok\n", encoding="utf-8")

        self._fake_sdk_builder(count=5)(
            self.repo, "a" * 40, workdir / "sdk", sys.executable, Cancellation()
        )
        installed_sdk = buildroot / "usr/share/aw/sdk"
        shutil.copytree(workdir / "sdk", installed_sdk)
        subprocess.run(["/bin/sh", "-c", script], cwd=workdir, check=True, timeout=15)

        manifest = buildroot / "usr/share/aw/providers/ws-ckpt/capabilities.json"
        manifest.write_text(json.dumps({**capabilities, "version": "999.0.0"}), encoding="utf-8")
        failed = subprocess.run(
            ["/bin/sh", "-c", script], cwd=workdir, capture_output=True, text=True, timeout=15
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('ws-ckpt/capabilities.json must declare top-level version "0.2.4"', failed.stderr)
        manifest.write_text(json.dumps(capabilities), encoding="utf-8")

        bridge = buildroot / "usr/libexec/aw/providers/ws-ckpt/aw-provider-ws-ckpt"
        bridge.chmod(0o644)
        self.assertNotEqual(
            subprocess.run(["/bin/sh", "-c", script], cwd=workdir, capture_output=True).returncode,
            0,
        )
        bridge.chmod(0o755)

        extra = installed_sdk / "unrecorded.tgz"
        extra.write_bytes(b"stray")
        self.assertNotEqual(
            subprocess.run(["/bin/sh", "-c", script], cwd=workdir, capture_output=True).returncode,
            0,
        )
        extra.unlink()

        shutil.copytree(
            REPO_ROOT / "distribution/packaging/aw",
            self.repo / "distribution/packaging/aw",
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (self.repo / "scripts").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(RPM_BUILD_SCRIPT, self.repo / "scripts/rpm-build.sh")
        self._write("providers/agent-sec-core/include/tid_session_abi.h", "/* abi */\n")

        stub_tool = self.tools / "sdk-stub"
        stub_tool.write_text(
            "#!/usr/bin/env python3\n"
            "import io, os, pathlib, sys, tarfile, zipfile\n"
            "name = pathlib.Path(sys.argv[0]).name\n"
            "if sys.argv[1:] == ['--version']:\n"
            "    print('stub 1.0')\n"
            "elif name == 'npm':\n"
            "    out = pathlib.Path(sys.argv[sys.argv.index('--pack-destination') + 1])\n"
            "    pkg = pathlib.Path.cwd().name\n"
            "    with tarfile.open(out / f'aw-{pkg}.tgz', 'w:gz') as arc:\n"
            "        info = tarfile.TarInfo('package/index.mjs')\n"
            "        info.size = 2\n"
            "        arc.addfile(info, io.BytesIO(b'ok'))\n"
            "elif sys.argv[1] == '-c':\n"
            "    import importlib.metadata\n"
            "    importlib.metadata.version = lambda n: '1.0'\n"
            "    exec(sys.argv[2])\n"
            "elif sys.argv[1:4] == ['-m', 'pip', 'wheel']:\n"
            "    src = pathlib.Path(sys.argv[sys.argv.index('--no-index') + 1]).name\n"
            "    out = pathlib.Path(sys.argv[sys.argv.index('--wheel-dir') + 1])\n"
            "    with zipfile.ZipFile(out / f'aw_{src}-0.2.4-py3-none-any.whl', 'w') as zf:\n"
            "        zf.writestr('aw_sdk/ok.py', b'ok')\n"
            "else:\n"
            "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        stub_tool.chmod(0o755)
        for tool_name in ("node", "npm", "python-stub"):
            (self.tools / tool_name).symlink_to(stub_tool)

        rpmbuild_log = self.root / "rpmbuild.args"
        fake_rpmbuild = self.tools / "rpmbuild"
        fake_rpmbuild.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" > "{rpmbuild_log}"\n',
            encoding="utf-8",
        )
        fake_rpmbuild.chmod(0o755)

        cand_with_spec = self._commit_all("wire rpm-build.sh aw", "1765210000")
        base_env = {
            **os.environ,
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "PYTHON": str(self.tools / "python-stub"),
            "CARGO": str(self.cargo_bin),
            "RPMBUILD": str(fake_rpmbuild),
            "DIST_TAG": ".alnx4",
            "ANOLIS_RELEASE": "2",
            "AW_PREFIX": "/opt/aw",
            "AW_NAMESPACE": "customns",
        }
        subprocess.run(
            ["bash", str(self.repo / "scripts/rpm-build.sh"), "aw"],
            cwd=self.repo,
            env=base_env,
            check=True,
            timeout=60,
        )
        recorded = rpmbuild_log.read_text(encoding="utf-8")
        self.assertIn("dist .alnx4", recorded)
        self.assertIn("anolis_release 2", recorded)
        self.assertIn("aw_prefix /opt/aw", recorded)
        self.assertIn("aw_namespace customns", recorded)

        # Remove aw.spec.in from HEAD: AW_CANDIDATE=<cand_with_spec> must still build cleanly,
        # while building HEAD (missing spec) without AW_SPEC_IN must fail cleanly.
        (self.repo / "src/aw/packaging/rpm/aw.spec.in").unlink()
        head_without_spec = self._commit_all("remove spec from HEAD", "1765220000")
        self.assertFalse((self.repo / "src/aw/packaging/rpm/aw.spec.in").exists())

        failed = subprocess.run(
            ["bash", str(self.repo / "scripts/rpm-build.sh"), "aw"],
            cwd=self.repo,
            env={**base_env, "AW_CANDIDATE": head_without_spec},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("pass --spec-template explicitly", failed.stderr)

        subprocess.run(
            ["bash", str(self.repo / "scripts/rpm-build.sh"), "aw"],
            cwd=self.repo,
            env={**base_env, "AW_CANDIDATE": cand_with_spec},
            check=True,
            timeout=60,
        )
        self.assertTrue((self.repo / "scripts/rpmbuild/SPECS/aw.spec").is_file())


if __name__ == "__main__":
    unittest.main()
