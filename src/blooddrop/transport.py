"""Fedora transport adapter for the BloodDrop protocol library."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
import ctypes
from dataclasses import dataclass, field
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

GROUP = "224.0.0.167"
PORT = 53317
BASE = "/api/localsend/v2/"
MAX_JSON = 512 * 1024
CHUNK = 256 * 1024
SMALL_FILE_LIMIT = 1024 * 1024
MAX_UPLOAD_LANES = 4
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
LOG = logging.getLogger(__name__)


class Protocol:
    """Use the Blood core to validate and encode LocalSend wire objects."""

    PEER, OFFER, ACCEPTANCE = 1, 2, 3

    def __init__(self, path=None):
        default = Path(__file__).resolve().parents[2] / "build" / "libblooddrop.so"
        path = path or os.environ.get("BLOODDROP_LIBRARY") or default
        self.library = ctypes.CDLL(str(path))
        self.codec = self.library.blooddrop_protocol
        self.codec.argtypes = [
            ctypes.c_uint8, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.c_size_t,
        ]
        self.codec.restype = ctypes.c_int64
        self.library.blood_thread_enter.argtypes = []
        self.library.blood_thread_enter.restype = ctypes.c_int32
        self.library.blood_thread_leave.argtypes = []
        self.library.blood_thread_leave.restype = None

    def convert(self, operation, data):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        if not data or len(data) > MAX_JSON:
            raise ValueError("Protocol message is empty or too large.")
        output = ctypes.create_string_buffer(MAX_JSON)
        if self.library.blood_thread_enter():
            raise ValueError("Could not enter the Blood runtime.")
        try:
            size = self.codec(operation, data, len(data), output, len(output))
        finally:
            self.library.blood_thread_leave()
        if size <= 0:
            raise ValueError("Invalid LocalSend protocol message.")
        return output.raw[:size]

    def decode(self, operation, data):
        return json.loads(self.convert(operation, data))


@dataclass
class Peer:
    address: str
    info: dict
    seen: float = field(default_factory=time.monotonic)

    @property
    def fingerprint(self):
        return self.info["fingerprint"].lower()


@dataclass
class ReceiveSession:
    address: str
    files: dict
    tokens: dict
    expires: float
    active: set = field(default_factory=set)


def tls_contexts(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # One atomic PEM holds both the key and certificate, including after a crash.
    identity = state / "identity.pem"
    if not identity.exists():
        with tempfile.TemporaryDirectory(dir=state) as name:
            staging = Path(name)
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-noenc",
                 "-days", "825", "-subj", "/CN=BloodDrop", "-keyout",
                 str(staging / "key"), "-out", str(staging / "cert")],
                check=True, capture_output=True,
            )
            bundle = staging / "identity.pem"
            bundle.touch(mode=0o600)
            bundle.write_bytes((staging / "key").read_bytes() + (staging / "cert").read_bytes())
            try:
                os.link(bundle, identity)
            except FileExistsError:
                pass
    pem = identity.read_text()
    certificate = pem[pem.index("-----BEGIN CERTIFICATE-----"):]
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()

    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname = False
    client.verify_mode = ssl.CERT_NONE  # The discovered peer fingerprint is checked before HTTP.
    for context in (server, client):
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        context.load_cert_chain(identity)
    return server, client, fingerprint


class SendCancelled(Exception):
    """The user stopped the current outgoing transfer."""


class SendControl:
    """Stop writes and wake up a sender blocked on its network connection."""

    def __init__(self):
        self._flag = threading.Event()
        self._aborted = threading.Event()
        self._lock = threading.Lock()
        self._sockets = {}

    @property
    def cancelled(self):
        return self._flag.is_set()

    def check(self):
        if self.cancelled:
            raise SendCancelled
        if self._aborted.is_set():
            raise ConnectionAbortedError("Another upload in the batch failed.")

    def attach(self, connection, active_socket):
        with self._lock:
            self.check()
            self._sockets[connection] = active_socket

    def detach(self):
        with self._lock:
            self._sockets.clear()

    def cancel(self):
        self._flag.set()
        self.abort()

    def abort(self):
        with self._lock:
            self._aborted.set()
            for active_socket in self._sockets.values():
                try:
                    active_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


class PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, peer, tls, timeout, control=None):
        super().__init__(peer.address, peer.info["port"], context=tls, timeout=timeout)
        self.fingerprint = peer.fingerprint
        self.control = control

    def connect(self):
        if self.control is not None:
            self.control.check()
        original_timeout = self.timeout
        self.timeout = min(original_timeout, 8)
        try:
            super().connect()
            self.sock.settimeout(original_timeout)
        finally:
            self.timeout = original_timeout
        actual = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(actual, self.fingerprint):
            self.close()
            raise ValueError("The device certificate changed. Rediscover the device before sending.")
        if self.control is not None:
            self.control.attach(self, self.sock)


class TransferServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, node, tls):
        super().__init__(address, Handler)
        self.node = node
        self.tls = tls
        self.slots = threading.BoundedSemaphore(16)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            request.settimeout(20)
            with self.tls.wrap_socket(request, server_side=True) as secured:
                self.finish_request(secured, address)
        except (OSError, ValueError):
            LOG.debug("Connection ended", exc_info=True)
        finally:
            self.shutdown_request(request)
            self.slots.release()


class ChunkedBody:
    """Decode a bounded HTTP/1.1 chunked upload from a LocalSend peer."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.budget = limit
        self.remaining = 0
        self.complete = False

    def next_chunk(self):
        line = self.stream.readline(129)
        if len(line) > 128 or not line.endswith(b"\r\n"):
            raise ValueError("Invalid upload chunk header.")
        length = line[:-2].split(b";", 1)[0]
        if not re.fullmatch(rb"[0-9a-fA-F]{1,16}", length):
            raise ValueError("Invalid upload chunk size.")
        self.remaining = int(length, 16)
        if self.remaining > self.budget:
            raise ValueError("Upload exceeds the accepted file size.")
        self.budget -= self.remaining
        if self.remaining == 0:
            for _ in range(16):
                trailer = self.stream.readline(1025)
                if trailer == b"\r\n":
                    self.complete = True
                    return
                if len(trailer) > 1024 or not trailer.endswith(b"\r\n"):
                    break
            raise ValueError("Invalid upload trailers.")

    def read(self, count):
        if not self.remaining and not self.complete:
            self.next_chunk()
        if self.complete:
            return b""
        data = self.stream.read(min(count, self.remaining))
        if not data:
            raise ValueError("The file upload ended early.")
        self.remaining -= len(data)
        if not self.remaining and self.stream.read(2) != b"\r\n":
            raise ValueError("Invalid upload chunk ending.")
        return data

    def finish(self):
        if not self.complete and (self.read(1) or not self.complete):
            raise ValueError("Upload exceeds the accepted file size.")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BloodDrop/0.2"
    sys_version = ""

    def log_message(self, format, *args):
        LOG.debug(format, *args)

    def answer(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json")
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def length(self, maximum):
        values = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(values) != 1:
            raise ValueError("Expected one Content-Length header.")
        if not values[0].isascii() or not values[0].isdecimal() or len(values[0]) > 20:
            raise ValueError("Invalid Content-Length.")
        size = int(values[0])
        if size > maximum:
            raise ValueError("Request body is too large.")
        return size

    def do_GET(self):
        if self.path == BASE + "info":
            self.answer(200, self.server.node.registration)
        else:
            self.answer(404)

    def do_POST(self):
        node = self.server.node
        address = self.client_address[0]
        target = urlsplit(self.path)
        try:
            if target.path == BASE + "register":
                node.remember(address, node.protocol.decode(Protocol.PEER, self.rfile.read(self.length(MAX_JSON))))
                self.answer(200, node.registration)
            elif target.path == BASE + "prepare-upload":
                offer = node.protocol.decode(Protocol.OFFER, self.rfile.read(self.length(MAX_JSON)))
                status, body = node.prepare(address, offer)
                self.answer(status, body)
            elif target.path == BASE + "upload":
                args = parse_qs(target.query, max_num_fields=8)
                session_id, file_id, token = (args[key][0] for key in ("sessionId", "fileId", "token"))
                encoding = self.headers.get_all("Transfer-Encoding", [])
                if encoding:
                    if encoding != ["chunked"] or self.headers.get("Content-Length") is not None:
                        raise ValueError("Invalid upload framing.")
                    size = None
                else:
                    size = self.length(2**64 - 1)
                self.answer(node.receive(address, session_id, file_id, token, size, self.rfile))
            elif target.path == BASE + "cancel":
                args = parse_qs(target.query, max_num_fields=8)
                self.answer(node.cancel(address, args["sessionId"][0]))
            else:
                self.answer(404)
        except (ValueError, KeyError):
            self.answer(400)
        except OSError:
            LOG.debug("I/O failed while handling a peer request", exc_info=True)


class Node:
    def __init__(self, protocol, state, downloads, on_offer, on_event, alias=None,
                 listen="0.0.0.0", port=PORT, multicast_interface="0.0.0.0", discovery_port=PORT):
        self.protocol = protocol
        self.downloads = downloads
        self.on_offer = on_offer
        self.on_event = on_event
        server_tls, self.client_tls, fingerprint = tls_contexts(state)
        self.lock = threading.Lock()
        self.peers = {}
        self.sessions = {}
        self.pending = False
        self.stopped = threading.Event()
        self.discovery = None
        self.multicast_interface = multicast_interface
        self.discovery_port = discovery_port
        self.server = TransferServer((listen, port), self, server_tls)
        self.info = {
            "alias": alias or socket.gethostname().split(".")[0] or "BloodDrop",
            "version": "2.2", "deviceModel": "BloodDrop", "deviceType": "desktop",
            "fingerprint": fingerprint, "port": self.server.server_port, "protocol": "https",
        }
        self.registration = protocol.convert(Protocol.PEER, self.info)

    def start(self, discover=True):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        if discover:
            udp = None
            try:
                udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                udp.bind(("", self.discovery_port))
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                               socket.inet_aton(GROUP) + socket.inet_aton(self.multicast_interface))
                if self.multicast_interface != "0.0.0.0":
                    udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                   socket.inet_aton(self.multicast_interface))
                udp.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                udp.settimeout(0.75)
            except OSError as error:
                if udp is not None:
                    udp.close()
                self.on_event("error", f"Device discovery could not start: {error}")
            else:
                self.discovery = udp
                threading.Thread(target=self.discover, daemon=True).start()

    def close(self):
        self.stopped.set()
        if self.discovery is not None:
            self.discovery.close()
        self.server.shutdown()
        self.server.server_close()

    def discover(self):
        next_announcement = 0
        while not self.stopped.is_set():
            try:
                if time.monotonic() >= next_announcement:
                    next_announcement = time.monotonic() + 8
                    self.discovery.sendto(
                        self.protocol.convert(Protocol.PEER, dict(self.info, announce=True)),
                        (GROUP, self.discovery_port),
                    )
                raw, (address, _) = self.discovery.recvfrom(8192)
                peer = self.remember(address, self.protocol.decode(Protocol.PEER, raw))
                if peer and peer.info["announce"]:
                    self.discovery.sendto(self.registration, (GROUP, self.discovery_port))
            except (ValueError, TimeoutError):
                continue
            except OSError:
                if not self.stopped.is_set():
                    LOG.debug("Discovery network unavailable", exc_info=True)
                    self.stopped.wait(1)

    def remember(self, address, info):
        peer = Peer(address, info)
        if peer.fingerprint == self.info["fingerprint"]:
            return None
        if info["protocol"] != "https" or not FINGERPRINT.fullmatch(peer.fingerprint):
            return None
        with self.lock:
            self.peers[peer.fingerprint] = peer
        return peer

    def nearby(self):
        now = time.monotonic()
        with self.lock:
            expired = [key for key, peer in self.peers.items() if now - peer.seen > 35]
            for key in expired:
                del self.peers[key]
            return sorted(self.peers.values(), key=lambda peer: peer.info["alias"].casefold())

    def connect(self, peer, timeout, control=None):
        connection = PinnedConnection(peer, self.client_tls, timeout, control)
        try:
            connection.connect()
        except BaseException:
            connection.close()
            raise
        return connection

    def send(self, peer, paths, control=None):
        control = control if control is not None else SendControl()
        try:
            with closing(self.connect(peer, 145, control)) as connection:
                self._send(peer, paths, connection, control)
        except (OSError, ValueError, http.client.HTTPException) as error:
            if control.cancelled:
                raise SendCancelled from error
            raise
        finally:
            control.detach()

    def _send(self, peer, paths, connection, control):
        files = {}
        sources = {}
        for path in paths:
            control.check()
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Choose regular files to send.")
            file_id = secrets.token_hex(8)
            files[file_id] = {
                "id": file_id, "fileName": path.name, "size": info.st_size,
                "fileType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            }
            sources[file_id] = path
        body = self.protocol.convert(Protocol.OFFER, {"info": self.info, "files": files})
        control.check()
        connection.request("POST", BASE + "prepare-upload", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        statuses = {401: "The receiver requires a PIN.", 403: "The receiver declined the transfer.",
                    409: "The receiver is busy."}
        if response.status != 200:
            raise ValueError(statuses.get(response.status, f"The receiver returned HTTP {response.status}."))
        accepted = self.protocol.decode(Protocol.ACCEPTANCE, response.read(MAX_JSON + 1))
        if not accepted["files"] or accepted["files"].keys() - files.keys():
            raise ValueError("The receiver did not return valid file selections.")
        session_id = accepted["sessionId"]
        connection.timeout = 30
        if connection.sock is not None:
            connection.sock.settimeout(30)
        uploads = [
            (sources[file_id], files[file_id]["size"], file_id, token)
            for file_id, token in accepted["files"].items()
        ]
        try:
            self.upload_batch(peer, connection, session_id, uploads, control)
        except (SendCancelled, OSError, ValueError, http.client.HTTPException):
            try:
                with closing(self.connect(peer, 3)) as cancel:
                    cancel.request("POST", BASE + "cancel?" + urlencode({"sessionId": session_id}), b"")
                    cancel.getresponse()
            except (OSError, ValueError, http.client.HTTPException):
                pass
            raise
        self.on_event("complete", f"Sent {len(accepted['files'])} file(s) to {peer.info['alias']}.")

    def upload_batch(self, peer, connection, session_id, uploads, control):
        def upload_lane(active_connection, lane):
            for path, size, file_id, token in lane:
                self.upload(active_connection, path, size, session_id, file_id, token, control, progress)

        def file_progress(name, done, size):
            self.on_event("progress", (name, done, size))

        progress = file_progress

        # Keep duplicate destination names ordered and reserve parallelism for small files.
        parallel = (
            len(uploads) >= MAX_UPLOAD_LANES
            and all(size <= SMALL_FILE_LIMIT for _, size, _, _ in uploads)
            and len({path.name for path, _, _, _ in uploads}) == len(uploads)
        )
        if not parallel:
            upload_lane(connection, uploads)
            return

        total = sum(size for _, size, _, _ in uploads)
        label = f"Sending {len(uploads)} files"
        progress_lock = threading.Lock()
        file_bytes = {}
        uploaded = 0

        def batch_progress(name, done, _size):
            nonlocal uploaded
            with progress_lock:
                uploaded += done - file_bytes.get(name, 0)
                file_bytes[name] = done
                self.on_event("progress", (label, uploaded, total))

        progress = batch_progress

        def upload_new_lane(lane):
            with closing(self.connect(peer, 30, control)) as active_connection:
                upload_lane(active_connection, lane)

        with ThreadPoolExecutor(max_workers=MAX_UPLOAD_LANES) as pool:
            pending = [pool.submit(upload_lane, connection, uploads[::MAX_UPLOAD_LANES])]
            pending.extend(
                pool.submit(upload_new_lane, uploads[lane::MAX_UPLOAD_LANES])
                for lane in range(1, MAX_UPLOAD_LANES)
            )
            try:
                for future in as_completed(pending):
                    future.result()
            except BaseException:
                control.abort()
                raise

    def upload(self, connection, path, size, session_id, file_id, token, control, progress):
        control.check()
        query = urlencode({"sessionId": session_id, "fileId": file_id, "token": token})
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != size:
                raise ValueError(f"{path.name} changed before it could be sent.")
            connection.putrequest("POST", BASE + "upload?" + query)
            connection.putheader("Content-Length", str(size))
            connection.putheader("Content-Type", "application/octet-stream")
            connection.endheaders()
            sent = 0
            while sent < size:
                control.check()
                chunk = stream.read(min(CHUNK, size - sent))
                if not chunk:
                    raise ValueError(f"{path.name} changed during the transfer.")
                connection.send(chunk)
                sent += len(chunk)
                progress(path.name, sent, size)
            control.check()
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"The receiver could not save {path.name} (HTTP {response.status}).")
            if response.read(MAX_JSON + 1):
                raise ValueError("The receiver returned an unexpected upload response.")

    def prepare(self, address, offer):
        with self.lock:
            now = time.monotonic()
            self.sessions = {
                key: session for key, session in self.sessions.items()
                if session.expires > now or session.active
            }
            if self.pending or self.sessions:
                return 409, b""
            self.pending = True
        try:
            if not self.on_offer(offer["info"]["alias"], tuple(offer["files"].values())):
                return 403, b""
            session_id = secrets.token_hex(24)
            tokens = {key: secrets.token_hex(24) for key in offer["files"]}
            response = self.protocol.convert(Protocol.ACCEPTANCE, {"sessionId": session_id, "files": tokens})
            with self.lock:
                self.sessions[session_id] = ReceiveSession(address, offer["files"], tokens, time.monotonic() + 120)
            return 200, response
        finally:
            with self.lock:
                self.pending = False

    def cancel(self, address, session_id):
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or session.address != address:
                return 403
            self.sessions.pop(session_id)
            return 200

    def receive(self, address, session_id, file_id, token, size, source):
        with self.lock:
            session = self.sessions.get(session_id)
            expected = session.tokens.get(file_id) if session and session.address == address else None
            if not expected or not hmac.compare_digest(expected.encode(), token.encode()) or session.expires < time.monotonic():
                return 403
            entry = session.files[file_id]
            if (size is not None and size != entry["size"]) or file_id in session.active:
                return 400
            session.active.add(file_id)
        try:
            stream = ChunkedBody(source, entry["size"]) if size is None else source
            return self.save(session_id, file_id, entry, stream)
        except OSError:
            self.on_event("error", f"Could not finish receiving {entry['fileName']}.")
            return 500
        finally:
            with self.lock:
                session.active.remove(file_id)

    def save(self, session_id, file_id, entry, source):
        self.downloads.mkdir(parents=True, exist_ok=True)
        name = entry["fileName"]
        size = entry["size"]
        expected_digest = entry["sha256"]
        digest = hashlib.sha256() if expected_digest else None
        with tempfile.NamedTemporaryFile(dir=self.downloads, prefix=".blooddrop-") as output:
            written = 0
            while written < size:
                chunk = source.read(min(CHUNK, size - written))
                if not chunk:
                    return 400
                output.write(chunk)
                if digest is not None:
                    digest.update(chunk)
                written += len(chunk)
                self.on_event("progress", (name, written, size))
            if isinstance(source, ChunkedBody):
                source.finish()
            output.flush()
            os.fsync(output.fileno())
            if digest is not None and not hmac.compare_digest(digest.hexdigest(), expected_digest.lower()):
                return 422
            with self.lock:
                session = self.sessions.get(session_id)
                if session is None:
                    return 403
                path = self.publish(output.name, name)
                del session.tokens[file_id]
                if not session.tokens:
                    del self.sessions[session_id]
        self.on_event("complete", f"Saved {path.name} to {self.downloads}.")
        return 200

    def publish(self, source, name):
        original = Path(name)
        for index in range(10000):
            candidate = original if index == 0 else Path(f"{original.stem[:45]} ({index}){original.suffix[:12]}")
            path = self.downloads / candidate
            try:
                os.link(source, path)
                return path
            except FileExistsError:
                continue
        raise OSError("Too many files with the same name.")
