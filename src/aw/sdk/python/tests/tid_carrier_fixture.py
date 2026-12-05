"""Observe the native thread ABI through an independent mapping."""

import json
import mmap
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest

from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier, SLOTS, STRIDE


class CarrierCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "table"
        self.registry = root / "registry"
        self.registry.write_text(
            json.dumps(
                {
                    "version": "aw-sec-session-registry/v1alpha1",
                    "next_slot": 3,
                    "sessions": {
                        k: {"slot": i, "active": True}
                        for i, k in enumerate(("a", "b"), 1)
                    },
                }
            )
        )
        self.registry.chmod(0o600)
        self.path.write_bytes(bytes(SLOTS * STRIDE))
        self.path.chmod(0o600)
        with self.path.open("rb") as file:
            self.view = self.enterContext(
                mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
            )
        self.resolver = SessionSlotResolver(self.registry)
        self.carrier = TidCarrier.from_mmap_file(
            self.path, self.resolver, translate_eperm=True
        )
        self.addCleanup(self.carrier.close)

    def row(self):
        tid = threading.get_native_id()
        return struct.unpack_from("=QQ", self.view, tid % SLOTS * STRIDE)

    def check(self, slot):
        owner, state = self.row()
        self.assertEqual(state, (slot << 32) | int(bool(slot)))
        if slot:
            self.assertEqual(owner, (os.getpid() << 32) | threading.get_native_id())
        return slot
