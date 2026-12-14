"""Keep the documented Python 3.10 benchmark import contract working."""

import importlib
import sys
from pathlib import Path


def test_campaign_runner_imports_without_typing_self():
    campaign_dir = Path(__file__).parents[1] / "campaign"
    sys.path.insert(0, str(campaign_dir))
    try:
        module = importlib.import_module("run_campaign")
    finally:
        sys.path.pop(0)
    assert hasattr(module, "TracerProcess")
