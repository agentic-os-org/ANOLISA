from types import SimpleNamespace
from unittest.mock import patch

from agent_sec_cli.cli import _format_table, _format_timestamp, app
from typer.testing import CliRunner

runner = CliRunner()


def test_format_timestamp_handles_none_and_non_string():
    assert _format_timestamp(None) == ""
    assert _format_timestamp(12345) == "12345"


def test_format_table_handles_none_and_non_string_fields():
    events = [
        SimpleNamespace(
            to_dict=lambda: {
                "event_type": None,
                "category": 42,
                "result": None,
                "timestamp": None,
            }
        )
    ]
    out = _format_table(events)
    assert "42" in out
    assert "succeeded" in out
    assert "1 event" in out


def test_events_rejects_non_finite_last_hours():
    with patch("agent_sec_cli.cli.get_reader") as mock_reader:
        for val in ("inf", "-inf", "nan"):
            res = runner.invoke(app, ["events", "--last-hours", val])
            assert res.exit_code == 1
            assert "finite" in res.output.lower()
        mock_reader.assert_not_called()
