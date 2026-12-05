"""Public SDK plugin with optional per-thread tool attribution."""

from ._carrier_plugin import configure
from ._native.sdk import QwenPawPlugin as NativePlugin


class QwenPawPlugin(NativePlugin):
    def __init__(self, instance, *, automatic=False, tid_carrier=None):
        super().__init__(instance, automatic=automatic)
        configure(self, tid_carrier)

    @staticmethod
    def from_config(config_file, *, tid_carrier=None, **options):
        return configure(
            NativePlugin.from_config(config_file, **options), tid_carrier, resident=True
        )
