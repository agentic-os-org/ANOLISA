"""Check the Skill and skipped server through the pinned Hermes plugin manager."""

from importlib.metadata import version

from hermes_cli.plugins import discover_plugins, get_plugin_manager
from tools.skills_tool import skill_view

assert version("hermes-agent") == "0.21.0"
discover_plugins()
manager = get_plugin_manager()
(skill,) = [
    s["name"]
    for s in manager.list_plugin_skill_metadata()
    if s["name"].endswith(":summarize")
]
assert "Use lookup to find" in skill_view(skill)
assert all("invalid" not in key for key in manager.get_portable_mcp_servers())
