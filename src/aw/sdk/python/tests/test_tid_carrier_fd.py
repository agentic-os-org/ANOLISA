"""Delegated Linux TID carrier admission and lifetime with userspace fixtures."""

import os
import tempfile
from unittest.mock import mock_open, patch

from aw_sdk import AwError
from aw_sdk._tid_map import SIZE, check_map
from aw_sdk.tid_carrier import TidCarrier
from tid_carrier_fixture import CarrierCase


class DelegatedCarrierTests(CarrierCase):
    def test_borrowed_descriptor_and_independent_mappings(self) -> None:
        with self.path.open("r+b") as source:
            fd = source.fileno()
            first = TidCarrier.from_fd(fd, self.resolver)
            self.addCleanup(first.close)
            self.assertEqual(os.fstat(fd).st_size, SIZE)

        with tempfile.TemporaryFile() as replacement:
            replacement.truncate(SIZE)
            self.assertEqual(replacement.fileno(), fd)
            second = TidCarrier.from_fd(fd, self.resolver)
            self.addCleanup(second.close)

            @second.wrap
            def nested() -> None:
                self.check(1)
                self.assertNotEqual(os.pread(fd, SIZE, 0), bytes(SIZE))
                with self.assertRaisesRegex(AwError, "tid_carrier_busy"):
                    first.close()
                raise RuntimeError("tool failed")

            with first.request("a"), second.request("b"):
                with self.assertRaisesRegex(RuntimeError, "tool failed"):
                    first.wrap(lambda: nested())()
            self.check(0)
            with first.request("b"):
                first.wrap(lambda: self.check(2))()
            first.close()
            first.close()
            self.assertEqual(self.row(), (0, 0))
            with self.assertRaisesRegex(AwError, "tid_carrier_closed"):
                first.request("a")
            second.close()
            self.assertEqual(os.pread(fd, SIZE, 0), bytes(SIZE))

    def test_invalid_descriptors_and_failed_initialization(self) -> None:
        for fd in (-1, True, 1.5, 2**32, "3"):
            with self.assertRaisesRegex(AwError, "tid_carrier_invalid_fd"):
                TidCarrier.from_fd(fd, self.resolver)
        with self.path.open("rb") as source:
            fd = source.fileno()
            with self.assertRaisesRegex(AwError, "tid_carrier_invalid_map"):
                TidCarrier.from_fd(fd, self.resolver)
        with self.assertRaises(OSError):
            TidCarrier.from_fd(fd, self.resolver)

        with tempfile.TemporaryFile() as file:
            fd = file.fileno()
            before = set(os.listdir("/proc/self/fd"))
            with self.assertRaisesRegex(AwError, "tid_carrier_invalid_size"):
                TidCarrier.from_fd(fd, self.resolver)
            file.truncate(SIZE)
            os.fchmod(fd, 0o644)
            with self.assertRaisesRegex(AwError, "tid_carrier_private_file_required"):
                TidCarrier.from_fd(fd, self.resolver)
            os.fchmod(fd, 0o600)
            with patch("aw_sdk.tid_carrier.check_atomics", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError):
                    TidCarrier.from_fd(fd, self.resolver)
            self.assertEqual(os.fstat(fd).st_size, SIZE)
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_delegated_map_requires_complete_kernel_metadata(self) -> None:
        metadata = (
            "pos:\t0\nmap_type:\t2\nkey_size:\t4\nvalue_size:\t16\n"
            "max_entries:\t1024\nmap_flags:\t0x400\n"
        )
        with patch("aw_sdk._tid_map._bpf", side_effect=AssertionError):
            with patch("builtins.open", mock_open(read_data=metadata)) as source:
                check_map(42)
                source.assert_called_once_with("/proc/self/fdinfo/42", encoding="ascii")
            for invalid in (
                "",
                metadata.replace("0x400", "0x0"),
                metadata.replace("1024", "512"),
                metadata.replace("type:\t2", "type:\t1"),
                metadata.replace("size:\t16", "size:\t8"),
                metadata.replace("size:\t4", "size:\tbad"),
            ):
                with patch("builtins.open", mock_open(read_data=invalid)):
                    with self.assertRaisesRegex(AwError, "tid_carrier_invalid_map"):
                        check_map(42)
