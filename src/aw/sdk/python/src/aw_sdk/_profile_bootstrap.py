"""Controlled, explicit bootstrap using trusted deployment and profile files."""

from __future__ import annotations

import stat

from aw_sdk._profile_eval import MAX_PROFILE_BYTES
from aw_sdk.deployment import SDK_PROFILE, _read_file, load_descriptor
from aw_sdk.profile_source import ProfileSource, SessionIdentity
from aw_sdk.transport import AwError


async def bootstrap_profile(
    profile_file: str,
    config_file: str,
    descriptor_file: str,
    *,
    target: str | None = None,
    cooperative: bool = False,
    session_id_context: SessionIdentity | None = None,
    timeout_ms: int = 5000,
) -> ProfileSource:
    """Install a profile from deployment-owned files and start its SDK binding.

    The descriptor binds the local configuration and selects the endpoint and
    target. AW Service supplies the active policy. Wrap the business request
    in `async with profile.request()` or supply its SDK SourceSession to
    `profile.request(session)`. Await teardown before stopping the loop.
    If required activation fails after verification, stop the application. Its
    installed entry points stay guarded until explicit teardown or process exit.
    """
    descriptor = load_descriptor(
        config_file,
        descriptor_file,
        SDK_PROFILE,
        target,
    )
    document, mode = _read_file(profile_file, MAX_PROFILE_BYTES)
    binding = descriptor.get("instrumentation_profiles")
    if binding and stat.S_IMODE(mode) not in (0o400, 0o600):
        raise AwError("source_profile_binding_mismatch")
    source = ProfileSource.for_deployment(
        document,
        availability=descriptor["availability"],
        session_id_context=session_id_context,
        binding=binding,
    )
    await source.activate(
        endpoint=descriptor["endpoint"],
        target=descriptor["target"],
        cooperative=cooperative,
        timeout_ms=timeout_ms,
    )
    return source
