"""Exercise actual HTTPS connections and verify the received file bytes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from urllib.parse import urlencode

from blooddrop.transport import BASE, CHUNK, Node, Peer, Protocol, SendCancelled, SendControl


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.protocol = Protocol()

    def node(self, name, accept=True, discovery_port=None):
        folder = self.root / name
        node = Node(
            self.protocol, folder / "state", folder / "received",
            lambda alias, files: accept, lambda kind, value: None,
            name, listen="127.0.0.1", port=0, multicast_interface="127.0.0.1",
            discovery_port=discovery_port or 53317,
        )
        node.start(discover=discovery_port is not None)
        self.addCleanup(node.close)
        return node

    def test_multicast_discovery(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", 0))
            port = udp.getsockname()[1]
        fedora = self.node("Fedora", discovery_port=port)
        phone = self.node("Phone", discovery_port=port)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (fedora.nearby() and phone.nearby()):
            time.sleep(0.05)
        self.assertEqual([peer.info["alias"] for peer in fedora.nearby()], ["Phone"])
        self.assertEqual([peer.info["alias"] for peer in phone.nearby()], ["Fedora"])

    def test_two_way_transfer_and_duplicate_names(self):
        fedora = self.node("Fedora")
        phone = self.node("Phone")
        path = self.root / "gönderi.bin"
        original = bytes(range(256)) * 2200
        path.write_bytes(original)
        empty = self.root / "empty.txt"
        empty.touch()

        target = Peer("127.0.0.1", phone.info)
        fedora.send(target, [path, empty])
        fedora.send(target, [path])
        self.assertEqual((phone.downloads / path.name).read_bytes(), original)
        self.assertEqual((phone.downloads / "gönderi (1).bin").read_bytes(), original)
        self.assertEqual((phone.downloads / "empty.txt").stat().st_size, 0)
        self.assertEqual(list(phone.downloads.glob(".blooddrop-*")), [])

        phone.send(Peer("127.0.0.1", fedora.info), [phone.downloads / path.name])
        self.assertEqual((fedora.downloads / path.name).read_bytes(), original)

    def test_small_batch_overlaps_uploads_and_reports_total_progress(self):
        sender = self.node("Sender")
        receiver = self.node("Receiver")
        paths = []
        for index in range(8):
            path = self.root / f"small-{index}.bin"
            path.write_bytes(bytes([index]) * 49152)
            paths.append(path)

        first_uploads = threading.Barrier(4)
        progress = []

        def synchronize_first_lanes(kind, payload):
            if kind == "progress" and payload[0] in {path.name for path in paths[:4]}:
                first_uploads.wait(4)

        receiver.on_event = synchronize_first_lanes
        sender.on_event = lambda kind, value: progress.append(value) if kind == "progress" else None
        sender.send(Peer("127.0.0.1", receiver.info), paths)

        self.assertEqual(progress[-1], ("Sending 8 files", 8 * 49152, 8 * 49152))
        self.assertEqual([done for _, done, _ in progress], sorted(done for _, done, _ in progress))
        for path in paths:
            self.assertEqual((receiver.downloads / path.name).read_bytes(), path.read_bytes())

    def test_cancel_stops_all_small_batch_lanes(self):
        sender = self.node("Sender")
        receiver = self.node("Receiver")
        paths = []
        for index in range(4):
            path = self.root / f"active-{index}.bin"
            path.write_bytes(b"x" * (4 * CHUNK))
            paths.append(path)
        active = threading.Barrier(5)
        release = threading.Event()
        control = SendControl()

        def pause_first_chunk(kind, payload):
            if kind == "progress" and payload[1] == CHUNK:
                active.wait(4)
                release.wait(4)

        receiver.on_event = pause_first_chunk
        with ThreadPoolExecutor() as pool:
            future = pool.submit(sender.send, Peer("127.0.0.1", receiver.info), paths, control)
            try:
                active.wait(4)
                control.cancel()
                with self.assertRaises(SendCancelled):
                    future.result(timeout=3)
            finally:
                release.set()

        with receiver.lock:
            self.assertFalse(receiver.sessions)
        self.assertFalse(any((receiver.downloads / path.name).exists() for path in paths))

    def test_cancel_in_progress_and_send_again(self):
        fedora = self.node("Fedora")
        receiver = self.node("Phone")
        peer = Peer("127.0.0.1", receiver.info)
        large = self.root / "large.bin"
        large.write_bytes(b"x" * (16 * CHUNK))
        control = SendControl()
        received_chunk = threading.Event()

        def receiver_event(kind, payload):
            if kind == "progress":
                received_chunk.set()

        def sender_event(kind, payload):
            if kind == "progress" and not control.cancelled:
                self.assertTrue(received_chunk.wait(3))
                control.cancel()

        receiver.on_event = receiver_event
        fedora.on_event = sender_event
        with self.assertRaises(SendCancelled):
            fedora.send(peer, [large], control)

        with receiver.lock:
            self.assertFalse(receiver.sessions, "The receiver must release the cancelled session.")
        self.assertFalse((receiver.downloads / large.name).exists())

        fedora.on_event = lambda *_: None
        small = self.root / "follow-up.txt"
        small.write_bytes(b"another transfer")
        fedora.send(peer, [small])
        self.assertEqual((receiver.downloads / small.name).read_bytes(), small.read_bytes())

        deadline = time.monotonic() + 3
        while list(receiver.downloads.glob(".blooddrop-*")) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(list(receiver.downloads.glob(".blooddrop-*")), [])

    def test_cancel_while_waiting_for_acceptance(self):
        fedora = self.node("Fedora")
        receiver = self.node("Phone")
        offered = threading.Event()
        release = threading.Event()

        def wait_for_decision(*_):
            offered.set()
            release.wait(4)
            return False

        receiver.on_offer = wait_for_decision
        path = self.root / "pending.txt"
        path.write_text("waiting")
        control = SendControl()
        with ThreadPoolExecutor() as pool:
            future = pool.submit(fedora.send, Peer("127.0.0.1", receiver.info), [path], control)
            try:
                self.assertTrue(offered.wait(3))
                control.cancel()
                with self.assertRaises(SendCancelled):
                    future.result(timeout=2)
            finally:
                release.set()
        self.assertFalse(receiver.downloads.exists())

    def test_declined_offer_and_pinned_certificate(self):
        sender = self.node("Sender")
        receiver = self.node("Receiver", accept=False)
        path = self.root / "sample.txt"
        path.write_text("hello")
        with self.assertRaisesRegex(ValueError, "declined"):
            sender.send(Peer("127.0.0.1", receiver.info), [path])
        self.assertFalse(receiver.downloads.exists())
        fake = Peer("127.0.0.1", dict(receiver.info, fingerprint="0" * 64))
        with self.assertRaisesRegex(ValueError, "certificate changed"):
            sender.send(fake, [path])

    def test_stock_wire_fields_and_checksum_rejection(self):
        sender = self.node("Sender")
        receiver = self.node("Receiver")
        peer = Peer("127.0.0.1", receiver.info)
        with closing(sender.connect(peer, 5)) as connection:
            connection.request("POST", BASE + "register", json.dumps(sender.info))
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["alias"], "Receiver")
        self.assertEqual(receiver.nearby()[0].info["alias"], "Sender")

        offer = {"info": sender.info, "files": {"f1": {
            "id": "f1", "fileName": "hello.txt", "size": 5, "fileType": "text/plain",
            "sha256": hashlib.sha256(b"hello").hexdigest(),
        }}}
        with closing(sender.connect(peer, 5)) as connection:
            connection.request("POST", BASE + "prepare-upload", json.dumps(offer))
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            accepted = json.loads(response.read())
        query = urlencode({
            "sessionId": accepted["sessionId"], "fileId": "f1", "token": accepted["files"]["f1"],
        })
        with closing(sender.connect(peer, 5)) as connection:
            connection.request("POST", BASE + "upload?" + query, b"wrong")
            self.assertEqual(connection.getresponse().status, 422)
        self.assertFalse((receiver.downloads / "hello.txt").exists())
        with closing(sender.connect(peer, 5)) as connection:
            connection.request("POST", BASE + "upload?" + query, iter([b"he", b"llo"]), encode_chunked=True)
            self.assertEqual(connection.getresponse().status, 200)
        self.assertEqual((receiver.downloads / "hello.txt").read_bytes(), b"hello")

    def test_rejects_path_traversal_offer(self):
        sender = self.node("Sender")
        receiver = self.node("Receiver")
        offer = {"info": sender.info, "files": {"f1": {
            "id": "f1", "fileName": "../outside", "size": 0, "fileType": "text/plain",
        }}}
        with closing(sender.connect(Peer("127.0.0.1", receiver.info), 5)) as connection:
            connection.request("POST", BASE + "prepare-upload", json.dumps(offer))
            self.assertEqual(connection.getresponse().status, 400)
        self.assertFalse(receiver.downloads.exists())


if __name__ == "__main__":
    unittest.main()
