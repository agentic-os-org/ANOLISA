# SWE-bench Runner Metadata Collectors

Metadata collectors run once per result and receive a read-only copy of the
agent metadata mapping. Register a collector through `AgentDescriptor` or the
legacy `register_metadata_collector()` API; registering the same collector
through both paths runs it once.

Collectors must return `CollectedMetadata`. A collector that mutates its input
or returns another type raises `TypeError` before result summaries or run
metadata are written.
