# SWE-bench Runner Agent Registry

[中文版](agent-registry_zh.md)

`list_available_agent_names()`, `is_known_agent()`, and `format_unknown_agent_error()` share one
runnable-agent set: every name `get_agent()` can resolve an adapter for (registered adapter classes,
lazy `_AGENT_MODULES` / `_ADAPTER_MODULES` entries, and descriptors declaring an adapter class or
module). Descriptor-only registrations are excluded.

Capability queries (`get_agent_descriptor()`, `agent_supports_run_option()`, `iter_required_binaries()`,
`iter_environment_checks()`) still read descriptor-only registrations. Lazy module paths are trusted:
broken paths fail on import, and modules registering no adapter raise a clear error.
