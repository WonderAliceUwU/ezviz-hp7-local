"""Live video from the HP7 panel over the LAN, with no EZVIZ account.

The panel serves video on ports 9010 (control) and 9020 (play). Control
messages are AES-128-CBC with the LAN video key, which on the HP7 is the
session key of its login (this server keeps it). The stream is ChaCha20,
keyed by an ECDH P-256 exchange inside the stream. What comes out is
MPEG-PS (H.264 or HEVC video, with audio).

The protocol was worked out by albrzmr (https://github.com/albrzmr/ezviz_hp7)
and vendored in ezviz_hp7 under the MIT license; this is a smaller asyncio
version of the same steps, using only the ``cryptography`` package.

``Video`` listens on a TCP port; every client that connects gets the panel's
live stream as MPEG-PS, starting at a keyframe, until it disconnects. For
example, in go2rtc: ``ffmpeg:tcp://127.0.0.1:8860#video=copy#audio=aac``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import struct
import time
import uuid
from collections.abc import Callable

from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

PORT_CONTROL, PORT_PLAY = 9010, 9020
INIT, INVITE, PLAY = 0x2013, 0x2011, 0x3105
MAGIC = b"\x9e\xba\xac\xe9"
IV = b"01234567" + b"\0" * 8
HEADER, TRAILER = 32, 32
TIMEOUT = 8.0
PACK = b"\x00\x00\x01\xba"  # MPEG-PS pack header
KEYFRAMES = (b"\x00\x00\x01\x40\x01", b"\x00\x00\x01\x67")  # HEVC VPS, H.264 SPS
MAX_LOOKBACK = 64 * 1024
MAX_WAIT_BUFFER = 2 * 1024 * 1024


# Control messages.
def encrypt(key: bytes, plain: bytes) -> bytes:
    padder = padding.PKCS7(128).padder()
    data = padder.update(plain) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(IV)).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def decrypt(key: bytes, data: bytes) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.CBC(IV)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(plain) + unpadder.finalize()


def packet(command: int, xml: str, key: bytes, number: int = 1) -> bytes:
    body = encrypt(key, xml.encode())
    head = (MAGIC + b"\x01\0\0\0" + struct.pack(">I", number) + b"\0\0\0\0" + struct.pack(">I", command)
            + b"\xff\xff\xff\xff" + struct.pack(">I", len(body)) + b"\0\0\0\0")
    return head + body + hashlib.md5(body).hexdigest().encode()


async def ask(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, command: int, xml: str,
              key: bytes) -> bytes:
    """Send one control message and return the plain answer."""
    writer.write(packet(command, xml, key))
    await writer.drain()
    head = await asyncio.wait_for(reader.readexactly(HEADER), TIMEOUT)
    if head[:4] != MAGIC:
        raise ConnectionError(f"not a panel answer: {head[:4].hex()}")
    size = struct.unpack(">I", head[24:28])[0]
    body = (await asyncio.wait_for(reader.readexactly(size + TRAILER), TIMEOUT))[:size]
    return body if body.startswith(b"<?xml") else decrypt(key, body)


def init_xml() -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<Request>\n\t<OperationCode>ABCDEFG</OperationCode>\n'
            "\t<Session>10011</Session>\n</Request>\n")


def invite_xml(station: str, public_key: str, channel: int = 1, sub: bool = False, port: int = 10105) -> str:
    kind, number = ("SUB", 2) if sub else ("MAIN", 1)
    return ('<?xml version="1.0" encoding="utf-8"?>\n<Request>\n\t<OperationCode>ABCDEFG</OperationCode>\n'
            f'\t<Channel RelatedDevice="{station}">{channel}</Channel>\n'
            f'\t<ReceiverInfo Address="" Port="{port}" ServerType="1" StreamType="{kind}" '
            f'NewStreamType="{number}" TransProto="TCP" />\n'
            "\t<IsEncrypt>TRUE</IsEncrypt>\n"
            f'\t<ReceiverInfoEx SessionID="" Port="{port}" />\n'
            '\t<Authentication Ticket="" BizCode="biz=1" Interval="180" />\n'
            f"\t<Uuid>{uuid.uuid4()}</Uuid>\n\t<Timestamp>{int(time.time() * 1000)}</Timestamp>\n"
            f"\t<PublicKey>{public_key}</PublicKey>\n</Request>\n")


def play_xml(session: int) -> str:
    return (f'<?xml version="1.0" encoding="utf-8"?>\n<Request>\n\t<Session>{session}</Session>\n'
            "\t<Rate>1</Rate>\n\t<Mode>-1</Mode>\n</Request>\n")


# The stream.
def chacha_nonce(wire: bytes) -> bytes:
    """The 4 nonce bytes on the wire, as the panel's library swaps them, padded to 12."""
    value = struct.unpack("<I", wire)[0]
    value = ((value & 0xFF00FF00) >> 8) | ((value & 0x00FF00FF) << 8)
    value = ((value >> 16) | (value << 16)) & 0xFFFFFFFF
    return struct.pack("<I", value) + b"\0" * 8


class Decoder:
    """Panel stream in, MPEG-PS out, starting at the first keyframe."""

    def __init__(self, private: ec.EllipticCurvePrivateKey) -> None:
        self.private, self.key = private, None
        self.buffer, self.waiting, self.out = bytearray(), bytearray(), bytearray()
        self.started = self.first = False

    def feed(self, data: bytes) -> bytes:
        self.buffer += data
        while len(self.buffer) >= 4:
            if self.buffer[0] != 0x24:  # resync on '$'
                del self.buffer[0]
                continue
            size = struct.unpack(">H", self.buffer[2:4])[0]
            if len(self.buffer) < 4 + size:
                break
            channel, payload = self.buffer[1], bytes(self.buffer[4 : 4 + size])
            del self.buffer[: 4 + size]
            if not self.first:
                self.first = True
                self._keys(payload)
            elif channel == 1 and self.key:
                self._data(payload)
        out, self.out = bytes(self.out), bytearray()
        return out

    def _keys(self, chunk: bytes) -> None:
        at = chunk.find(b"\x24\x01")
        if at < 0:
            raise ConnectionError("the stream did not start with its key exchange")
        hello = chunk[at:]
        size = hello[2]
        sealed = hello[0x0B + size : 0x0B + size + 32]
        peer = serialization.load_der_public_key(hello[0x2B + size : 0x2B + size + 91])
        shared = self.private.exchange(ec.ECDH(), peer)
        self.key = Cipher(algorithms.AES(shared), modes.ECB()).decryptor().update(sealed)

    def _data(self, chunk: bytes) -> None:
        inner = chunk[4:]
        if inner[:2] != b"\x24\x02" or len(inner) < 0x0B + TRAILER:
            return
        nonce = b"\0\0\0\0" + chacha_nonce(inner[7:11])  # counter 0, then the 12-byte nonce
        plain = Cipher(algorithms.ChaCha20(self.key, nonce), None).decryptor().update(inner[0x0B:-TRAILER])
        if self.started:
            self.out += plain
            return
        self.waiting += plain
        found = [at for at in (bytes(self.waiting).find(k) for k in KEYFRAMES) if at >= 0]
        if found:
            keyframe = min(found)
            pack = bytes(self.waiting).rfind(PACK, 0, keyframe)
            start = pack if pack >= 0 and keyframe - pack <= MAX_LOOKBACK else keyframe
            self.out += self.waiting[start:]
            self.waiting.clear()
            self.started = True
        elif len(self.waiting) > MAX_WAIT_BUFFER:
            del self.waiting[: -MAX_WAIT_BUFFER // 2]


async def open_stream(host: str, station: str, key: bytes, sub: bool = False,
                      ports: tuple[int, int] = (PORT_CONTROL, PORT_PLAY)):
    """INIT, INVITE and PLAY; returns the play link and a decoder for it."""
    private = ec.generate_private_key(ec.SECP256R1())
    public = base64.b64encode(private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    for command, xml in ((INIT, init_xml()), (INVITE, invite_xml(station, public, sub=sub))):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, ports[0]), TIMEOUT)
        try:
            answer = await ask(reader, writer, command, xml, key)
        finally:
            writer.close()
    found = re.search(rb"<Session>(\d+)</Session>", answer)
    if not found:
        result = re.search(rb"<Result>(-?\d+)</Result>", answer)
        raise ConnectionError(f"the panel refused the video (result {result[1].decode() if result else '?'})")
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, ports[1]), TIMEOUT)
    try:
        await ask(reader, writer, PLAY, play_xml(int(found[1])), key)
    except BaseException:
        writer.close()
        raise
    return reader, writer, Decoder(private)


class Video:
    """Serve the panel's live video on a TCP port as MPEG-PS."""

    def __init__(self, port: int, where: Callable[[], tuple[str | None, str | None, bytes | None]],
                 sub: bool = False, ports: tuple[int, int] = (PORT_CONTROL, PORT_PLAY)) -> None:
        self.port, self.where, self.sub, self.ports = port, where, sub, ports  # where() -> (panel, station, key)
        self._listener: asyncio.Server | None = None

    async def start(self) -> None:
        self._listener = await asyncio.start_server(self._serve, "0.0.0.0", self.port)
        _LOGGER.info("video on %d", self.port)

    async def stop(self) -> None:
        if self._listener:
            self._listener.close()

    async def _serve(self, client_reader: asyncio.StreamReader, client: asyncio.StreamWriter) -> None:
        peer = client.get_extra_info("peername")[0]
        host, station, key = self.where()
        if not (host and station and key):
            _LOGGER.warning("video: not ready (panel %s, station %s, key %s)", host, station, bool(key))
            client.close()
            return
        sent, started = 0, time.monotonic()
        panel = None
        try:
            reader, panel, decoder = await open_stream(host, station, key, self.sub, self.ports)
            _LOGGER.info("video: %s watching", peer)
            gone = asyncio.ensure_future(client_reader.read())  # ends when the client leaves
            while not gone.done():
                chunk = await asyncio.wait_for(reader.read(65536), TIMEOUT)
                if not chunk:
                    break
                out = decoder.feed(chunk)
                if out:
                    client.write(out)
                    await client.drain()
                    sent += len(out)
            gone.cancel()
        except (OSError, TimeoutError, asyncio.IncompleteReadError, ValueError) as err:
            _LOGGER.warning("video: %s", err or type(err).__name__)
        finally:
            if panel:
                panel.close()
            client.close()
            _LOGGER.info("video: %s left after %.0f s, %d KB", peer, time.monotonic() - started, sent // 1024)
