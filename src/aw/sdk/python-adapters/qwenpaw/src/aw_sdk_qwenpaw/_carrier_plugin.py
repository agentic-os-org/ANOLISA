"""Optional package-side integration with the packaged native plugin lifecycle."""

import os

from aw_sdk import AwError


def configure(plugin, carrier, *, resident=False, external=False):
    path = os.environ.get("AW_TID_CARRIER_MAP")
    registry = os.environ.get("AW_TID_SESSION_REGISTRY")
    if carrier is None and path is None and registry is None:
        return plugin
    if carrier is None:
        from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

        if not path or not registry:
            raise AwError("tid_carrier_configuration_incomplete")
        resolver = SessionSlotResolver(registry)
        if path.startswith("file:"):
            carrier = TidCarrier.from_mmap_file(
                path[5:], resolver, translate_eperm=True
            )
        else:
            carrier = TidCarrier.from_bpf_pin(path, resolver, translate_eperm=True)

    from ._carrier_middleware import (
        Attribution,
        ToolBindings,
        register_resident,
        unregister_resident,
    )
    from .sight import SightCarrier

    admission = None
    if isinstance(carrier, SightCarrier):
        plugin.instance._qwenpaw_sight = carrier
    elif not external:
        from ._carrier_admission import SessionAdmissions

        admission = SessionAdmissions(plugin.instance, carrier)
        plugin.instance._qwenpaw_tid_admission = admission
    bindings = ToolBindings(carrier)
    register = plugin.register

    def middleware(context, _config):
        cwd = plugin.instance.cwd
        if resident:
            cwd = os.path.realpath(getattr(context, "workspace_dir", os.getcwd()))
        return Attribution(bindings, plugin.instance.target, cwd, admission)

    async def close():
        if admission is not None:
            await admission.close()
        await bindings.close()
        if getattr(plugin.instance, "_qwenpaw_sight", None) is carrier:
            del plugin.instance._qwenpaw_sight
        if resident:
            unregister_resident(bindings)

    def install(api):
        register(api)
        api.register_middleware(middleware, priority=0)
        api.register_shutdown_hook("aw-tid-close", close)
        if resident:
            register_resident(bindings)

    plugin.register = install
    return plugin
