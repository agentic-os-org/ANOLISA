"""Check optional deployment selection and the lifetime of a QwenPaw reply."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from aw_sdk.sight_session_writer import SightSessionWriter
from aw_sdk_qwenpaw import open_optional_sight_carrier
from aw_sdk_qwenpaw.sight import SightCarrier
from test_qwenpaw_sight import _SightCase


class DeploymentTests(unittest.TestCase):
    def test_disabled_worker_needs_no_atomics(self) -> None:
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import sys
from unittest.mock import patch

with patch("ctypes.PyDLL", side_effect=OSError("no libatomic")) as load:
    from aw_sdk_qwenpaw import open_optional_sight_carrier

    assert open_optional_sight_carrier() is None
    assert open_optional_sight_carrier(enabled=False, fd=3) is None
    assert "aw_sdk._tid_map" not in sys.modules
    assert "aw_sdk.sight_session_writer" not in sys.modules
    load.assert_not_called()
""",
            ],
            env=dict(os.environ, AW_SIGHT_CARRIER_ENABLED="0"),
            check=True,
            timeout=5,
        )


class CarrierFactoryTests(_SightCase):
    async def test_optional_carrier_rejects_a_replaced_reply_scope(self) -> None:
        self.assertIsNone(SightCarrier.from_deployment(enabled=False))
        with patch.object(
            SightSessionWriter, "from_deployment", return_value=self.writer
        ):
            carrier = open_optional_sight_carrier(enabled=True)
        assert isinstance(carrier, SightCarrier)
        self.carrier = carrier
        self.addCleanup(carrier.close)
        task = self.task()

        with carrier.request("one", "old"):
            carrier._attach("one", task)
            with self.bind("one")():
                delayed = carrier.wrap(lambda: carrier.capture(self.fail))()
            task.binding = dict(task.binding)
            before = self.view[:]
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                delayed()
            with self.bind("one")(), self.assertRaisesRegex(AwError, "unacknowledged"):
                carrier.wrap(self.fail)()
            self.assertEqual(self.view[:], before)
            with carrier.request("two", "live"):
                carrier._attach("two", self.task())
                with self.bind("two")():
                    carrier.wrap(self.check)("live")
            self.check()
