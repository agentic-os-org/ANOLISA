"""Public after-only plugin with optional externally bound session attribution."""

from ._carrier_plugin import configure
from ._native.after_only import AfterOnlyPlugin as NativePlugin


class AfterOnlyPlugin(NativePlugin):
    def __init__(self, *, tid_carrier=None, **options):
        super().__init__(**options)
        configure(self, tid_carrier, resident=True, external=True)
