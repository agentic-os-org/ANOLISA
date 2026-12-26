"""Optional native App integration; import only in applications using QwenPaw."""

from typing import TYPE_CHECKING, Unpack

if TYPE_CHECKING:
    from aw_sdk.deployment import SightDeployment
    from aw_sdk_qwenpaw.sight import SightCarrier

__all__ = [
    "AfterOnlyPlugin",
    "QwenPawApprovalPlugin",
    "QwenPawPlugin",
    "open_optional_sight_carrier",
    "prepare_runtime",
]


def open_optional_sight_carrier(
    **options: Unpack["SightDeployment"],
) -> "SightCarrier | None":
    """Load the native writer only when the deployment selects Sight."""
    from aw_sdk.deployment import sight_enabled

    if not sight_enabled(options):
        return None
    from aw_sdk_qwenpaw.sight import SightCarrier

    return SightCarrier.from_deployment(**options)


def prepare_runtime() -> bool:
    """Install optional native acceleration before plugin loading; start no services.

    Returns whether the verified QwenPaw 2.1.1b3 path optimization is installed.
    Repeated calls are safe. Unsupported or absent runtimes keep native behavior.
    The patch lasts until process exit; changing it requires an App restart.
    """
    from aw_sdk_qwenpaw._native.aw_paths import prepare_runtime as prepare

    return prepare()


def __getattr__(name: str):
    if name == "QwenPawApprovalPlugin":
        from ._approvals import QwenPawApprovalPlugin

        return QwenPawApprovalPlugin
    if name in ("AfterOnlyPlugin", "QwenPawPlugin"):
        prepare_runtime()
    if name == "AfterOnlyPlugin":
        from aw_sdk_qwenpaw._after import AfterOnlyPlugin

        return AfterOnlyPlugin
    if name == "QwenPawPlugin":
        from aw_sdk_qwenpaw._sdk import QwenPawPlugin

        return QwenPawPlugin
    raise AttributeError(name)
