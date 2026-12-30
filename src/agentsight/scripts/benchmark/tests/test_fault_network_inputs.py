"""Invalid host and port inputs must fail before sockets or artifacts are created."""

import sys
from pathlib import Path

import pytest
from test_benchmark import fault_injector, mock_llm_server


class ReachedNetwork(Exception):
    """Stop a valid command at the first observable network boundary."""


INVALID_HOSTS = [
    "",
    "   ",
    " 127.0.0.1 ",
    "local host",
    "127.0.0.1\n",
    "https://127.0.0.1",
    "127.0.0.1:8443",
    "127.0.0.1/24",
    "[::1]",
    "[127.0.0.1]",
    "user@127.0.0.1",
    "127.0.0.1?x",
    "127.0.0.1#x",
    "127.0.0.1\\",
    "本地主机",
    "１２７.０.０.１",
]
MOCK_INVALID_HOSTS = [*INVALID_HOSTS, "::1"]


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--port", "0"),
        ("--port", "-1"),
        ("--port", "65536"),
        ("--port", "70000"),
        *[("--host", value) for value in INVALID_HOSTS],
        ("--watch-pid", "0"),
        ("--watch-pid", "-5"),
    ],
)
def test_fault_injector_rejects_invalid_network_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    value: str,
) -> None:
    output = tmp_path / "fault.json"
    output.write_text("previous evidence")
    args = ["fault_injector.py", f"{option}={value}", "--output", str(output)]

    def unexpected(*args: object) -> dict[str, object]:
        pytest.fail("invalid network input reached injection")

    monkeypatch.setattr(fault_injector, "inject", unexpected)
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as excinfo:
        fault_injector.main()
    assert output.read_text() == "previous evidence"
    assert isinstance(excinfo.value.code, str)
    assert excinfo.value.code.startswith(f"{option} must")


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--port", "0"),
        ("--port", "-1"),
        ("--port", "65536"),
        ("--port", "70000"),
        *[("--host", value) for value in MOCK_INVALID_HOSTS],
    ],
)
def test_mock_llm_server_rejects_invalid_network_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    value: str,
) -> None:
    ledger = tmp_path / "ledger"

    def unexpected(*args: object) -> None:
        pytest.fail("invalid network input reached recorder creation")

    monkeypatch.setattr(mock_llm_server, "RequestRecorder", unexpected)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mock_llm_server.py",
            "--cert",
            "absent.pem",
            "--key",
            "absent.key",
            "--request-log-dir",
            str(ledger),
            f"{option}={value}",
        ],
    )
    with pytest.raises(SystemExit) as excinfo:
        mock_llm_server.main()
    assert not ledger.exists()
    assert isinstance(excinfo.value.code, str)
    assert excinfo.value.code.startswith(f"{option} must")


@pytest.mark.parametrize("port", ["8443", "65535", "1"])
def test_valid_port_and_host_keep_the_existing_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    def boundary(*args: object) -> dict[str, object]:
        raise ReachedNetwork

    monkeypatch.setattr(fault_injector, "inject", boundary)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fault_injector.py",
            "--host=127.0.0.1",
            "--port=" + port,
            "--output",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(ReachedNetwork):
        fault_injector.main()


def test_ipv6_host_still_reaches_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boundary(*args: object) -> dict[str, object]:
        raise ReachedNetwork

    monkeypatch.setattr(fault_injector, "inject", boundary)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fault_injector.py",
            "--host=::1",
            "--port=8443",
            "--output",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(ReachedNetwork):
        fault_injector.main()


@pytest.mark.parametrize(
    ("host", "port"),
    [("127.0.0.1", "8443"), ("localhost", "65535"), ("127.0.0.1", "1")],
)
def test_valid_mock_network_inputs_keep_the_existing_entrypoint(
    monkeypatch: pytest.MonkeyPatch, host: str, port: str
) -> None:
    def boundary(*args: object) -> None:
        raise ReachedNetwork

    monkeypatch.setattr(mock_llm_server, "RequestRecorder", boundary)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "mock_llm_server.py",
            "--cert",
            "absent",
            "--key",
            "absent",
            f"--host={host}",
            f"--port={port}",
        ],
    )
    with pytest.raises(ReachedNetwork):
        mock_llm_server.main()


def test_positive_watch_pid_still_reaches_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boundary(*args: object) -> dict[str, object]:
        raise ReachedNetwork

    monkeypatch.setattr(fault_injector, "inject", boundary)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fault_injector.py",
            "--port=8443",
            "--watch-pid=1",
            "--output",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(ReachedNetwork):
        fault_injector.main()
