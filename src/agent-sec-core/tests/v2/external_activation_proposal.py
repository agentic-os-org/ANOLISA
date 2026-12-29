"""Linux-only actual sec-core sender/provider entrypoints against an isolated proposal stub."""

import argparse
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from external_activation_entry import Daemon, command, seed, tree_state

PROTOCOL = "sec-core.external-activation.proposal.v1"


def scenario(binaries: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="asc13000-proposal-") as temporary:
        root = Path(temporary)
        source = root / "source"
        seed(source, "proposal")
        skill = root / "mounted"
        skill.mkdir()
        assert command(["mount", "--bind", str(source), str(skill)]).returncode == 0
        assert command(["mount", "-o", "remount,bind,ro", str(skill)]).returncode == 0
        state = root / "external"
        state.mkdir(mode=0o700)
        endpoint = root / "proposal.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(endpoint))
        endpoint.chmod(0o600)
        listener.listen()
        listener.settimeout(0.1)
        stopped = threading.Event()
        requests: list[dict] = []
        mode: list[Any] = [False]
        failures: list[str] = []
        active: list[Any] = [None]

        def serve() -> None:
            while not stopped.is_set():
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(2)
                    try:
                        with connection.makefile("rb") as stream:
                            request = json.loads(stream.readline(16384))
                        requests.append(request)
                        assert set(request) == {
                            "protocol",
                            "requestId",
                            "canonicalSkillDir",
                        }
                        assert request["protocol"] == PROTOCOL
                        assert request["canonicalSkillDir"] == str(skill)
                        if active[0] is not None:
                            queried = active[0].cli(
                                "resolve",
                                str(skill),
                                "--json",
                                "--external-protocol-proposal",
                            )
                            assert queried["canonicalSkillDir"] == str(skill)
                        response = dict(request)
                        response["packageViewInstalled"] = mode[0] is not False
                        response["projectionViewInstalled"] = mode[0] is not False
                        if mode[0] == "wrong":
                            response["canonicalSkillDir"] = "/wrong"
                        if mode[0] == "nonce":
                            response["requestId"] = []
                        if mode[0] == "protocol":
                            response["protocol"] = "legacy"
                        if mode[0] == "partial":
                            response["projectionViewInstalled"] = False
                        if mode[0] == "timeout":
                            time.sleep(1.2)
                            continue
                        if mode[0] == "oversized":
                            connection.sendall(b" " * (16 * 1024) + b"\n")
                            continue
                        if mode[0] == "closed":
                            continue
                        if mode[0] == "malformed":
                            connection.sendall(b"malformed\n")
                            continue
                        connection.sendall(json.dumps(response).encode() + b"\n")
                    except Exception as error:
                        failures.append(str(error))

        thread = threading.Thread(target=serve)
        thread.start()
        daemon = None
        frozen = tree_state(skill)
        try:
            config = {
                "stateDir": str(root / "keys"),
                "enableDefaultSkillDirs": False,
                "externalActivation": {
                    "stateRoot": str(state),
                    "skillDirs": [str(skill)],
                },
                "externalRefreshProposalSocket": str(endpoint),
            }
            daemon = Daemon(binaries, root, config)
            active[0] = daemon
            findings = root / "findings.json"
            findings.write_text("[]")
            result = daemon.cli("certify", str(skill), "--findings", str(findings))
            assert result["activation"]["refreshPending"] is True
            shown = daemon.cli("show", str(skill))
            marker = (
                Path(shown["externalActivation"]["stateDirectory"])
                / ".skill-meta/refresh-pending.json"
            )
            assert marker.exists() and requests
            legacy = daemon.cli("resolve", str(skill), "--json")
            assert legacy["schemaVersion"] == 1 and legacy["decision"] == "hidden"
            proposed = daemon.cli(
                "resolve", str(skill), "--json", "--external-protocol-proposal"
            )
            assert proposed["protocol"] == PROTOCOL
            assert proposed["canonicalSkillDir"] == str(skill)
            assert proposed["targetKind"] == "relative_to_state_dir"
            assert proposed["decision"] == "fallback"
            for invalid in [
                "wrong",
                "nonce",
                "protocol",
                "partial",
                "closed",
                "malformed",
                "timeout",
                "oversized",
            ]:
                mode[0] = invalid
                assert daemon.cli("activate", str(skill))["refreshPending"] is True
                assert marker.exists()
            before = len(requests)
            endpoint.chmod(0o666)
            assert daemon.cli("activate", str(skill))["refreshPending"] is True
            assert len(requests) == before
            endpoint.chmod(0o600)
            unavailable = endpoint.with_suffix(".unavailable")
            endpoint.rename(unavailable)
            assert daemon.cli("activate", str(skill))["refreshPending"] is True
            assert len(requests) == before
            unavailable.rename(endpoint)
            mode[0] = True
            assert daemon.cli("activate", str(skill))["refreshPending"] is False
            assert not marker.exists()
            daemon.cli("decide", str(skill), "--action", "block")
            revoked = daemon.cli(
                "resolve", str(skill), "--json", "--external-protocol-proposal"
            )
            assert revoked["decision"] == "hidden" and revoked["target"] is None
            active[0] = None
            daemon.close()
            daemon = Daemon(binaries, root, config)
            active[0] = daemon
            assert daemon.cli("resolve", str(skill), "--json")["decision"] == "hidden"
            assert frozen == tree_state(skill)
            assert not failures, failures
            print(
                "PROPOSAL_REAL_ENTRY: real CLI/RPC sender and provider; NACK, wrong identity, retry, positive stub ACK, revoke/restart; legacy hidden; RO hashes/xattrs unchanged; NO real SkillFS views",
                flush=True,
            )
        finally:
            active[0] = None
            if daemon is not None:
                daemon.close()
            stopped.set()
            thread.join(timeout=3)
            listener.close()
            assert command(["umount", str(skill)]).returncode == 0


def main() -> None:
    assert os.geteuid() == 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path, required=True)
    scenario(parser.parse_args().bin)


if __name__ == "__main__":
    main()
