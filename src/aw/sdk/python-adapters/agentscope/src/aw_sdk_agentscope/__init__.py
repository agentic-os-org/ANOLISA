"""Optional AgentScope factory integration for the AW SDK."""


def approval_agent(**options):
    """Open a pinned, presenter-equipped AgentScope factory on the current event loop."""
    from .factory import approval_agent as create

    return create(**options)
