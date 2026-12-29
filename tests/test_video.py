"""Live video: a simulated panel that speaks the HP7's LAN protocol."""
from __future__ import annotations

import asyncio
import base64
import re
import struct

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from hp7cloud import video
from tests.test_server import port

KEY = b"0123456789abcdef"
STREAM = b"junk" + video.PACK + b"\x00\x00\x01\x67sps" + b"frame" * 50


class Panel:
    """Answers INIT, INVITE and PLAY, then sends STREAM encrypted like the HP7 does."""

    def __init__(self) -> None:
        self.ports = (port(), port())
        self.asked: list[bytes] = []

    async def start(self) -> None:
        self.servers = [await asyncio.start_server(self._control, "127.0.0.1", self.ports[0]),
                        await asyncio.start_server(self._play, "127.0.0.1", self.ports[1])]

    async def stop(self) -> None:
        for server in self.servers:
            server.close()

    async def _answer(self, reader, writer, xml: bytes) -> bytes:
        head = await reader.readexactly(video.HEADER)
        size = struct.unpack(">I", head[24:28])[0]
        plain = video.decrypt(KEY, (await reader.readexactly(size + video.TRAILER))[:size])
        self.asked.append(plain)
        writer.write(video.packet(struct.unpack(">I", head[16:20])[0], xml.decode(), KEY))
        await writer.drain()
        return plain

    async def _control(self, reader, writer) -> None:
        asked = await self._answer(reader, writer, b"<Response><Result>0</Result><Session>77</Session></Response>")
        found = re.search(rb"<PublicKey>([^<]+)</PublicKey>", asked)
        if found:
            self.client_key = serialization.load_der_public_key(base64.b64decode(found[1]))
        writer.close()

    async def _play(self, reader, writer) -> None:
        await self._answer(reader, writer, b"<Response><Result>0</Result></Response>")
        private = ec.generate_private_key(ec.SECP256R1())
        shared = private.exchange(ec.ECDH(), self.client_key)
        stream_key = bytes(range(32))
        sealed = Cipher(algorithms.AES(shared), modes.ECB()).encryptor().update(stream_key)
        public = private.public_key().public_bytes(serialization.Encoding.DER,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
        hello = b"\x24\x01\x00" + b"\0" * 8 + sealed + public + b"\0" * 40  # header size 0
        first = b"IMKH" + b"\0" * 36 + hello
        writer.write(b"$\x01" + struct.pack(">H", len(first)) + first)
        for at in range(0, len(STREAM), 100):
            wire_nonce = struct.pack(">I", at + 1)
            nonce = b"\0\0\0\0" + video.chacha_nonce(wire_nonce)
            body = Cipher(algorithms.ChaCha20(stream_key, nonce), None).encryptor().update(STREAM[at:at + 100])
            inner = b"\x24\x02\x00\x00\x00\x00\x00" + wire_nonce + body + b"\0" * video.TRAILER
            chunk = b"\0\0\0\0" + inner
            writer.write(b"$\x01" + struct.pack(">H", len(chunk)) + chunk)
        await writer.drain()
        await asyncio.sleep(0.5)
        writer.close()


def test_control_messages_round_trip():
    wire = video.packet(video.INIT, video.init_xml(), KEY, 3)
    assert wire[:4] == video.MAGIC and struct.unpack(">I", wire[8:12])[0] == 3
    size = struct.unpack(">I", wire[24:28])[0]
    assert video.decrypt(KEY, wire[32:32 + size]).decode() == video.init_xml()


async def test_video_from_a_simulated_panel():
    panel = Panel()
    await panel.start()
    served = video.Video(port(), lambda: ("127.0.0.1", "BC0000002", KEY), ports=panel.ports)
    await served.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        got = b""
        while len(got) < len(STREAM) - 4:
            chunk = await asyncio.wait_for(reader.read(65536), 5)
            if not chunk:
                break
            got += chunk
        assert got == STREAM[4:]  # from the pack header before the first keyframe
        assert b'RelatedDevice="BC0000002"' in panel.asked[1] and b"<Session>77</Session>" in panel.asked[2]
        writer.close()
    finally:
        await served.stop()
        await panel.stop()


async def test_video_waits_for_what_it_needs():
    served = video.Video(port(), lambda: (None, "BC0000002", KEY))
    await served.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", served.port)
        assert await asyncio.wait_for(reader.read(), 3) == b""  # closed: no panel address yet
    finally:
        await served.stop()
