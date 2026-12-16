"""Select the packaged SDK's lifecycle observer at the native on_reply seam."""

from . import _framework_plugin


def __getattr__(name):
    return getattr(_framework_plugin, name)


async def observe_session_start(started, session, hooks, scope):
    instance = getattr(scope, "instance", None)
    if instance is None:
        instance = getattr(getattr(scope, "plugin", None), "instance", None)
    admission = getattr(instance, "__dict__", {}).get("_qwenpaw_tid_admission")
    if admission is None:
        return await _framework_plugin.observe_session_start(
            started, session, hooks, scope
        )
    await admission.observe(started, session, scope)
