"""Exercise descriptor ownership and receipts without requiring BPF privileges."""

import json
import mmap
import os
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from aw_sdk import AwError
from aw_sdk import sight_session_writer as sight
from aw_sdk._tid_map import map_region


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(sight.platform, "machine", return_value="x86_64")
        )
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = root + "/handoff"
        self.listener = self.enterContext(
            socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        )
        self.listener.bind(self.path)
        self.listener.listen()
        self.listener.settimeout(3)
        self.pool = self.enterContext(ThreadPoolExecutor(1))
        self.table = self.enterContext(tempfile.TemporaryFile())
        self.table.truncate(65536)
        self.status = dict(
            registration_id=str(uuid4()),
            instance_key=str(uuid4()),
            carrier_abi=3,
        )
        self.options = dict(
            peer_uid=os.geteuid(),
            registration_id=self.status["registration_id"],
            instance_key=self.status["instance_key"],
            aw_instance_id="worker",
        )
        self.packet = json.dumps([3, 1024, 64, self.status]).encode()

    def serve(self, count=1, packet=None, reject_ack=False):
        with self.listener.accept()[0] as peer:
            peer.settimeout(3)
            if reject_ack:
                peer.shutdown(socket.SHUT_RD)
            if count is not None:
                socket.send_fds(
                    peer, [packet or self.packet], [self.table.fileno()] * count
                )
            return peer.recv(4096)

    def test_reject_invalid_delivery_and_close_all_descriptors(self):
        for count, packet, options, reason in (
            (None, None, {"timeout_ms": 20}, "handoff_failed"),
            (None, None, {"peer_uid": os.geteuid() + 1}, "binding_mismatch"),
            (0, None, {}, "invalid_handoff"),
            (1, b"x" * 4097, {}, "invalid_handoff"),
            (2, None, {}, "invalid_handoff"),
            (3, None, {}, "invalid_handoff"),
            (1, None, {}, "invalid_map"),
        ):
            with self.subTest(count=count, reason=reason):
                before = set(os.listdir("/proc/self/fd"))
                receipt = self.pool.submit(self.serve, count, packet)
                with self.assertRaisesRegex(AwError, "tid_carrier_" + reason):
                    sight.SightSessionWriter.connect(
                        self.path, **(self.options | options)
                    )
                self.assertEqual(receipt.result(timeout=4), b"")
                self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_receipt_follows_mapping_and_failed_send_releases_it(self):
        mappings = []

        def fixture(fd, stride, **kwargs):
            self.assertFalse(os.get_inheritable(fd))
            self.assertTrue(kwargs["sender_verified"])
            mappings.append(map_region(fd, stride))
            return mappings[-1]

        self.enterContext(patch.object(sight, "map_region", side_effect=fixture))
        for field in ("registration_id", "instance_key"):
            receipt = self.pool.submit(self.serve)
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                sight.SightSessionWriter.connect(
                    self.path, **(self.options | {field: str(uuid4())})
                )
            self.assertEqual(receipt.result(timeout=4), b"")
        self.assertFalse(mappings)
        receipt = self.pool.submit(self.serve, reject_ack=True)
        with self.assertRaisesRegex(AwError, "handoff_failed"):
            sight.SightSessionWriter.connect(self.path, **self.options)
        self.assertEqual(receipt.result(timeout=4), b"")
        self.assertTrue(mappings[-1].closed)
        receipt = self.pool.submit(self.serve)
        writer = sight.SightSessionWriter.connect(self.path, **self.options)
        self.addCleanup(writer.close)
        self.assertEqual(
            json.loads(receipt.result(timeout=4)),
            dict(registration_id=self.status["registration_id"], carrier_abi=3),
        )
        self.assertTrue(writer(sight.SessionKeyIdentity("worker", "a")))
        self.assertTrue(writer(None))

    def test_sender_assignment_without_preconfigured_uuids(self):
        opts = dict(peer_uid=os.geteuid(), aw_instance_id="worker")
        self.enterContext(patch.dict(os.environ, AW_SIGHT_CARRIER_SOCKET=self.path))
        for field in ("registration_id", "instance_key"):
            for value in (None, "bad", "00000000-0000-0000-0000-000000000000"):
                packet = json.dumps(
                    [3, 1024, 64, self.status | {field: value}]
                ).encode()
                receipt = self.pool.submit(self.serve, packet=packet)
                with self.assertRaisesRegex(AwError, "binding_mismatch"):
                    sight.SightSessionWriter.connect(**opts)
                self.assertEqual(receipt.result(timeout=4), b"")

        def fixture(fd, stride, **kwargs):
            return map_region(fd, stride)

        self.enterContext(patch.object(sight, "map_region", side_effect=fixture))
        receipt = self.pool.submit(self.serve)
        writer = sight.SightSessionWriter.connect(**opts)
        self.addCleanup(writer.close)
        self.assertEqual(
            json.loads(receipt.result(timeout=4)),
            dict(registration_id=self.status["registration_id"], carrier_abi=3),
        )

    def test_socket_precedence(self):
        with patch.dict(os.environ, clear=True), patch.object(
            socket, "socket"
        ) as factory:
            peer = factory.return_value.__enter__.return_value
            peer.connect.side_effect = OSError()
            for explicit, expected in (
                (None, "/run/agent-sec-core/carrier.sock"),
                ("/explicit", "/explicit"),
                (None, "/from-env"),
            ):
                with self.assertRaisesRegex(AwError, "handoff_failed"):
                    sight.SightSessionWriter.connect(
                        explicit, peer_uid=1, aw_instance_id="worker"
                    )
                peer.connect.assert_called_with(expected)
                os.environ["AW_SIGHT_CARRIER_SOCKET"] = "/from-env"

    def test_optional_environment_handoff(self) -> None:
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "AW_SIGHT_CARRIER_ENABLED": "1",
                    "AW_SIGHT_CARRIER_SOCKET": self.path,
                    "AW_SIGHT_CARRIER_PEER_UID": str(os.geteuid()),
                    "AW_SIGHT_CARRIER_AW_INSTANCE_ID": "worker",
                    "AW_SIGHT_CARRIER_REGISTRATION_ID": self.status["registration_id"],
                    "AW_SIGHT_CARRIER_INSTANCE_KEY": self.status["instance_key"],
                },
                clear=True,
            )
        )
        for override in (
            {"peer_uid": os.geteuid() + 1},
            {"instance_key": str(uuid4())},
        ):
            count = None if "peer_uid" in override else 1
            receipt = self.pool.submit(self.serve, count)
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                sight.SightSessionWriter.from_deployment(**override)
            self.assertEqual(receipt.result(timeout=4), b"")

        def fixture(fd: int, stride: int, *, sender_verified: bool) -> mmap.mmap:
            self.assertTrue(sender_verified)
            return map_region(fd, stride)

        with patch.object(sight, "map_region", side_effect=fixture):
            receipt = self.pool.submit(self.serve)
            writer = sight.SightSessionWriter.from_deployment()
            assert writer is not None
            self.addCleanup(writer.close)
            self.assertEqual(
                json.loads(receipt.result(timeout=4)),
                {
                    "registration_id": self.status["registration_id"],
                    "carrier_abi": 3,
                },
            )
            self.assertTrue(writer(sight.SessionKeyIdentity("worker", "文é ")))
            self.assertTrue(writer(None))
        self.listener.close()
        with self.assertRaisesRegex(AwError, "handoff_failed"):
            sight.SightSessionWriter.from_deployment()
