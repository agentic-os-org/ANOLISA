import json
from unittest.mock import patch

from hermes import _on_session_end, _on_session_start
from hermes.checkpoint_manager import CheckpointManager, CommandOutput
from hermes.config import HermesPluginConfig


def test_hooks_pass_resolved_workspace_to_create_checkpoint(tmp_path):
    cfg = HermesPluginConfig(workspace="my-project", auto_checkpoint=True)
    mgr = CheckpointManager(cfg)
    resolved = str(tmp_path / "my-project")
    recorded = []

    def fake_run(args):
        recorded.append(args)
        if args[0] == "status":
            return CommandOutput(
                0, json.dumps({"workspaces": [{"path": resolved}]}), ""
            )
        return CommandOutput(0, "", "")

    with (
        patch("hermes.get_manager", return_value=mgr),
        patch("hermes.checkpoint_manager.get_manager", return_value=mgr),
        patch.object(mgr, "_run", side_effect=fake_run),
    ):
        _on_session_start(session_id="s1")
        _on_session_end(session_id="s1")

    ckpt_calls = [args for args in recorded if args[0] == "checkpoint"]
    assert len(ckpt_calls) == 2
    for args in ckpt_calls:
        ws_idx = args.index("--workspace") + 1
        assert args[ws_idx] == resolved
