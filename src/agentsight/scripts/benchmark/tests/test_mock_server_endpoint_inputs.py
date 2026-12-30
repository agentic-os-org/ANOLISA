"""Invalid mock server endpoints must fail before the server or ledger exists."""

import sys
from pathlib import Path

import pytest
from test_benchmark import mock_llm_server


class ReachedNetwork(Exception):
    """Stop a valid command at the first observable server boundary."""


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--port", "0"),
        ("--port", "-1"),
        ("--port", "65536"),
        ("--port", "70000"),
        ("--host", ""),
        ("--host", "   "),
        ("--host", " 127.0.0.1 "),
        ("--host", "local host"),
        ("--host", "127.0.0.1\n"),
    ],
)
def test_mock_server_rejects_invalid_endpoint_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: str,
    value: str,
) -> None:
    ledger = tmp_path / "ledger"

    def unexpected(*args: object) -> None:
        pytest.fail("invalid endpoint reached recorder creation")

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
    assert isinstance(excinfo.value.code, str)
    assert "Traceback" not in str(excinfo.value.code)
    assert not ledger.exists()
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("host", "port"),
    [("127.0.0.1", 8443), ("::1", 65535), ("localhost", 1)],
)
def test_valid_endpoints_keep_the_existing_entrypoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, port: int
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
            "absent.pem",
            "--key",
            "absent.key",
            "--host=" + host,
            "--port=" + str(port),
        ],
    )
    with pytest.raises(ReachedNetwork):
        mock_llm_server.main()
