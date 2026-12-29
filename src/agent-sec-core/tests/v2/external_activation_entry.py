"""Root-only Linux acceptance through real daemon and CLI processes, with real RO mounts.

No SkillFS consumer is simulated here: its unavailable refresh/provider extension is
asserted as pending/hidden. The executor fixture tests the future reload port.
"""

import argparse
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def command(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False, **kwargs)


def tree_state(root: Path) -> dict:
    result = {}
    for item in [root, *sorted(root.rglob("*"))]:
        metadata = item.stat()
        result[str(item.relative_to(root))] = {
            "mode": metadata.st_mode,
            "mtimeNs": metadata.st_mtime_ns,
            "ctimeNs": metadata.st_ctime_ns,
            "content": (
                hashlib.sha256(item.read_bytes()).hexdigest()
                if item.is_file()
                else None
            ),
            "xattrs": {
                name: os.getxattr(item, name).hex() for name in os.listxattr(item)
            },
        }
    return result


class Daemon:
    def __init__(self, binaries: Path, domain: Path, config: dict) -> None:
        self.binaries = binaries
        self.domain = domain
        self.socket = domain / "daemon.sock"
        path = domain / "skillsec.json"
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        self.log = (domain / "daemon.log").open("a")
        env = dict(os.environ)
        env.pop("AGENT_SEC_TEST_SKIP_SERVER_UID_CHECK", None)
        env["AGENT_SEC_DATA_DIR"] = str(domain / "data")
        self.process = subprocess.Popen(
            [
                str(binaries / "agent-sec-daemon"),
                "--socket",
                str(self.socket),
                "--skillsec-config",
                str(path),
            ],
            stdout=self.log,
            stderr=self.log,
            env=env,
        )
        for _ in range(300):
            if self.process.poll() is not None:
                self.close()
                raise AssertionError((domain / "daemon.log").read_text())
            if self.socket.exists():
                return
            time.sleep(0.1)
        self.close()
        raise AssertionError("daemon readiness deadline exceeded")

    def cli(self, *args: str, success: bool | None = True) -> dict:
        result = command(
            [
                str(self.binaries / "agent-sec-cli"),
                "--socket",
                str(self.socket),
                "skillsec",
                *args,
            ]
        )
        assert success is None or (result.returncode == 0) == success, (
            args,
            result.returncode,
            result.stdout,
            result.stderr,
        )
        assert result.stdout.strip(), (args, result.stderr)
        value = json.loads(result.stdout)
        print(
            json.dumps(
                {"argv": list(args), "exit": result.returncode, "result": value}
            ),
            flush=True,
        )
        return value

    def raw(self, params: dict) -> dict:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.connect(str(self.socket))
            stream.sendall(
                json.dumps({"method": "action.skill_sec", "params": params}).encode()
                + b"\n"
            )
            with stream.makefile("rb") as response:
                return json.loads(response.readline())

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=45)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
                raise AssertionError("daemon failed to drain")
        self.log.close()


def seed(path: Path, version: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(
        f"---\nname: demo\ndescription: synthetic {version}\n---\n# {version}\n"
    )


def scenario(binaries: Path, domain: Path, external: bool) -> None:
    domain.mkdir(mode=0o700)
    ordinary = domain / "ordinary"
    seed(ordinary, "ordinary")
    findings = domain / "findings.json"
    findings.write_text("[]")
    risk_findings = domain / "risk-findings.json"
    risk_findings.write_text(
        json.dumps(
            [
                {
                    "rule": "fixture",
                    "level": "deny",
                    "message": "synthetic review required",
                }
            ]
        )
    )
    state = domain / "external"
    state.mkdir(mode=0o700)
    mounts = []
    daemon = None
    try:
        for package in ("a", "b"):
            backing = domain / f"backing-{package}"
            seed(backing / "skills/demo", "v1")
            (backing / "plugin.json").write_text(
                json.dumps(
                    {
                        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                        "name": package,
                    }
                )
            )
            os.setxattr(
                backing / "skills/demo",
                "user.agent_sec.skill_ledger.activation",
                b"package-owned",
            )
            mount = domain / package
            mount.mkdir()
            result = command(["mount", "--bind", str(backing), str(mount)])
            assert result.returncode == 0, result.stderr
            mounts.append(mount)
            result = command(["mount", "-o", "remount,bind,ro", str(mount)])
            assert result.returncode == 0, result.stderr
            mounted = command(
                [
                    "findmnt",
                    "--noheadings",
                    "--output",
                    "OPTIONS",
                    "--target",
                    str(mount),
                ]
            )
            assert mounted.returncode == 0 and "ro" in mounted.stdout.strip().split(
                ","
            ), mounted.stdout
            print(
                json.dumps({"mount": str(mount), "options": mounted.stdout.strip()}),
                flush=True,
            )
        skills = [mount / "skills/demo" for mount in mounts]
        config = {
            "stateDir": str(domain / "keys"),
            "enableDefaultSkillDirs": False,
            "managedSkillDirs": [str(ordinary), *map(str, skills)],
        }
        if external:
            config["externalActivation"] = {
                "stateRoot": str(state),
                "skillDirs": [*map(str, skills), str(domain / "missing/skills/demo")],
            }
        before = [tree_state(mount) for mount in mounts]
        daemon = Daemon(binaries, domain, config)
        if external:
            unavailable = daemon.cli(
                "show", str(domain / "missing/skills/demo"), success=False
            )
            assert "error" in unavailable
        first = daemon.cli(
            "certify",
            str(skills[0]),
            "--findings",
            str(risk_findings if external else findings),
            success=external,
        )
        if not external:
            assert "Read-only file system" in json.dumps(first), first
            assert before == [tree_state(mount) for mount in mounts]
            print(
                "BASELINE_REAL_ENTRY: EROFS through CLI/RPC; package contents and xattrs unchanged",
                flush=True,
            )
            return
        assert first["activation"]["contractWritten"] is True
        assert first["activation"]["target"] is None
        assert (
            daemon.cli("show", str(skills[0]))["externalActivation"]["decision"][
                "decision"
            ]
            == "hidden"
        )
        approved = daemon.cli("decide", str(skills[0]), "--action", "allow")
        assert approved["activation"]["activeVersionId"] == "v000001"
        assert first["activation"]["refreshPending"] is True
        assert "#13001" in first["activation"]["refreshError"]
        assert before == [tree_state(mount) for mount in mounts]
        daemon.cli("certify", str(skills[1]), "--findings", str(findings))
        first_show = daemon.cli("show", str(skills[0]))
        assert first_show["externalActivation"]["refreshPending"] is True
        other_show = daemon.cli("show", str(skills[1]))
        assert (
            first_show["externalActivation"]["stateDirectory"]
            != other_show["externalActivation"]["stateDirectory"]
        )
        daemon.close()
        daemon = None
        # This explicit fixture release update is separate from activation operations.
        # History v1 is retained; all remaining operations must preserve this fixed v2 package.
        seed(domain / "backing-a/skills/demo", "v2")
        frozen = [tree_state(mount) for mount in mounts]
        daemon = Daemon(binaries, domain, config)
        daemon.cli("scan", str(skills[0]), "--json")
        latest = daemon.cli("show", str(skills[0]))
        v2 = latest["latestVersionId"]
        assert v2 != "v000001", latest
        daemon.cli("decide", str(skills[0]), "--action", "allow")
        for version in ["v000001", v2, "v000001"]:
            selected = daemon.cli(
                "decide", str(skills[0]), "--action", "rollback", "--version", version
            )
            assert selected["activation"]["refreshPending"] is True
            shown = daemon.cli("show", str(skills[0]))
            decision = shown["externalActivation"]["decision"]
            assert decision["decision"] == "fallback"
            snapshot = (
                Path(shown["externalActivation"]["stateDirectory"]) / decision["target"]
            )
            assert (
                (snapshot / "SKILL.md")
                .read_text()
                .endswith("# v1\n" if version == "v000001" else "# v2\n")
            )
            assert frozen == [tree_state(mount) for mount in mounts]
        provider = daemon.cli("resolve", str(skills[0]), "--json")
        assert provider["schemaVersion"] == 1 and provider["decision"] == "hidden"
        assert provider["target"] is None and provider["targetKind"] is None
        assert "#13001" in provider["reason"]
        state_dir = Path(
            daemon.cli("show", str(skills[0]))["externalActivation"]["stateDirectory"]
        )
        marker = state_dir / ".skill-meta/refresh-pending.json"
        old_generation = marker.read_bytes()
        retry = daemon.cli("activate", str(skills[0]))
        assert retry["refreshPending"] is True and marker.exists()
        assert marker.read_bytes() != old_generation
        stale_latest = (state_dir / ".skill-meta/latest.json").read_bytes()
        stale_activation = (state_dir / ".skill-meta/activation.json").read_bytes()
        daemon.cli("decide", str(skills[0]), "--action", "block")
        blocked = daemon.cli("show", str(skills[0]))
        assert blocked["externalActivation"]["decision"]["decision"] == "hidden"
        assert blocked["externalActivation"]["decision"]["targetKind"] is None
        assert (
            json.loads((state_dir / ".skill-meta/activation.json").read_text())[
                "target"
            ]
            is None
        )
        daemon.close()
        # Model a disk split after the signed revoke write but before latest/activation writes.
        # This fixture injection is not a forced process crash or a filesystem fault test.
        (state_dir / ".skill-meta/latest.json").write_bytes(stale_latest)
        (state_dir / ".skill-meta/activation.json").write_bytes(stale_activation)
        daemon = Daemon(binaries, domain, config)
        assert (
            daemon.cli("show", str(skills[0]))["externalActivation"]["decision"][
                "decision"
            ]
            == "hidden"
        )
        daemon.cli("scan", str(skills[0]), "--json")
        assert (
            daemon.cli("show", str(skills[0]))["externalActivation"]["decision"][
                "decision"
            ]
            == "hidden"
        )
        with ThreadPoolExecutor(max_workers=4) as pool:
            pending_decisions = [
                pool.submit(
                    daemon.cli,
                    "decide",
                    str(skills[0]),
                    "--action",
                    "block",
                    success=None,
                )
                for _ in range(4)
            ]
            outcomes = [item.result() for item in pending_decisions]
        for outcome in outcomes:
            if outcome.get("status") == "error":
                # Existing bounded daemon admission may reject simultaneous operations.
                assert "SkillSec is busy; retry" in outcome["error"]
                outcome = daemon.cli("decide", str(skills[0]), "--action", "block")
            assert outcome["activation"]["exposureState"] == "hidden"
        assert daemon.cli("audit", str(skills[0]))["valid"] is True
        daemon.close()
        daemon = Daemon(binaries, domain, config)
        assert (
            daemon.cli("show", str(skills[0]))["externalActivation"]["decision"][
                "decision"
            ]
            == "hidden"
        )
        assert daemon.raw(
            {"command": "activate", "skillDir": str(skills[0]), "stateRoot": "/invalid"}
        ).get("error")
        assert (
            daemon.cli("show", str(skills[1]))["externalActivation"]["decision"][
                "decision"
            ]
            == "fallback"
        )
        normal = daemon.cli("certify", str(ordinary), "--findings", str(findings))
        assert normal["activation"]["activationPending"] is False
        assert normal["activation"]["activationXattr"]["written"] is True
        normal_decision = daemon.cli("resolve", str(ordinary), "--json")
        assert normal_decision["decision"] == "fallback"
        assert normal_decision["targetKind"] == "relative_to_skill_dir"
        assert frozen == [tree_state(mount) for mount in mounts]
        assert all(not (skill / ".skill-meta").exists() for skill in skills)
        print(
            "FIXED_REAL_ENTRY: CLI -> authenticated root daemon RPC -> external lifecycle, isolated names, pending retry, v1 hidden, ordinary compatibility, unchanged package hashes/xattrs",
            flush=True,
        )
    finally:
        if daemon is not None:
            daemon.close()
        for mount in reversed(mounts):
            result = command(["umount", str(mount)])
            assert result.returncode == 0, result.stderr


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-bin", type=Path)
    parser.add_argument("--new-bin", type=Path, required=True)
    args = parser.parse_args()
    assert (
        sys.platform == "linux" and os.geteuid() == 0
    ), "run only as root in an isolated Linux VM/container"
    os.umask(0o022)
    with tempfile.TemporaryDirectory(prefix="asc13000-entry-") as temporary:
        root = Path(temporary)
        if args.baseline_bin:
            scenario(args.baseline_bin, root / "baseline", False)
        scenario(args.new_bin, root / "fixed", True)


if __name__ == "__main__":
    main()
