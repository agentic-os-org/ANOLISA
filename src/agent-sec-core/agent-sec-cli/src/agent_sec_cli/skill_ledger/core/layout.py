"""Resolve the durable storage layout for one Skill Ledger operation."""

from agent_sec_cli.skill_ledger.config import (
    LEDGER_STORE_EMBEDDED,
)
from agent_sec_cli.skill_ledger.core.live_root import ResolvedSkillRoot
from agent_sec_cli.skill_ledger.models.manifest import ManifestIdentity
from agent_sec_cli.skill_ledger.store import (
    CentralStore,
    LedgerLayout,
    store_mode,
)


def skill_layout(root: ResolvedSkillRoot, *, create: bool) -> LedgerLayout:
    """Return the layout for *root* under the configured store mode.

    Embedded layouts keep addressing ``root.io_dir`` exactly as before so
    behavior and schema-v1 bytes are unchanged. Central layouts bind the
    canonical identity while still reading and writing content through the
    resolved I/O root.
    """
    if store_mode() == LEDGER_STORE_EMBEDDED:
        return LedgerLayout.embedded(root.io_dir)
    store = CentralStore()
    identity = store.resolve_identity(root.canonical_dir, create=create)
    if identity is None:
        return LedgerLayout.central_unregistered(store.root, root.io_dir)
    return LedgerLayout.central(store.root, identity, root.io_dir)


def layout_identity(layout: LedgerLayout) -> ManifestIdentity | None:
    """Return the signed identity a layout binds manifests to."""
    if layout.identity is None:
        return None
    return layout.identity.to_manifest_identity()
