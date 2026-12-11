"""Unit tests for skill_ledger CLI forwarding."""

from unittest.mock import patch

from typer.testing import CliRunner

from agent_sec_cli.security_middleware.result import ActionResult
from agent_sec_cli.skill_ledger.cli import app

runner = CliRunner()


def test_forward_handles_none_and_non_dict_data() -> None:
    """_forward must preserve error and exit_code when ActionResult.data is None."""
    malformed = ActionResult(
        success=False,
        data=None,
        stdout="",
        error="backend failed",
        exit_code=2,
    )
    with patch("agent_sec_cli.skill_ledger.cli.invoke", return_value=malformed):
        rv = runner.invoke(app, ["status"])
    assert rv.exit_code == 2
    assert "backend failed" in rv.output
