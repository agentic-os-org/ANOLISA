# SPDX-License-Identifier: MIT
"""Required guide documents shared by the crawler and cache selector."""

DOC_URLS = [
    ("releasenotes", "/zh/alinux/releasenotes"),
    ("agentic-os", "/zh/alinux/agentic-os"),
    ("getting-started", "/zh/alinux/agentic-os-getting-started"),
    ("cosh-usage", "/zh/alinux/how-to-use-alibaba-cloud-linux-4-agentic-edition"),
    ("configuration", "/zh/alinux/manage-configurations"),
    ("extensibility", "/zh/alinux/extensibility-for-skill-and-mcp"),
    ("agentsight", "/zh/alinux/how-to-use-agentsight"),
    ("agentseccore", "/zh/alinux/how-to-use-agentseccore"),
    ("tokenless", "/zh/alinux/how-to-use-tokenless"),
    ("ws-ckpt", "/zh/alinux/how-to-use-ws-ckpt"),
    ("deploy-openclaw", "/zh/alinux/deploy-openclaw-claude-code-in-one-step"),
    ("resize-ecs", "/zh/alinux/resize-ecs-online-in-one-sentence"),
    ("faq", "/zh/alinux/faq"),
]

REQUIRED_DOC_NAMES = tuple(name for name, _ in DOC_URLS)
