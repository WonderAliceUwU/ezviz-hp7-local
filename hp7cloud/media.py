"""Receive what the outdoor station sends when it is told to open a media link.

For now this only records: it is how we learn the station's side of EZVIZ's
media relay, so that voice can stay at home.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

_LOGGER = logging.getLogger(__name__)
KEEP = 256 * 1024
WAIT = 20.0


AUDIO = 2  # interleaved channel the station uses for audio; 1 is its hello


def adts_frames(data: bytes):
    """Split an ADTS stream into frames."""
    at = 0
    while at + 7 <= len(data) and data[at] == 0xFF and data[at + 1] & 0xF0 == 0xF0:
        size = (data[at + 3] & 3) << 11 | data[at + 4] << 3 | data[at + 5] >> 5
        if size < 7:
            return
        yield data[at : at + size]
        at += size


def audio_packet(frame: bytes) -> bytes:
    """One AAC frame the way the station sends and, we expect, takes it."""
    payload = b"\x41\0\0\0" + frame
    return b"$" + bytes([AUDIO]) + len(payload).to_bytes(2, "big") + payload


def read_packets(pending: bytes):
    """Whole ``$``-framed packets at the start of ``pending``: ([(channel, payload)], rest)."""
    packets = []
    while len(pending) >= 4 and pending[0] == 0x24:
        size = int.from_bytes(pending[2:4], "big")
        if len(pending) < 4 + size:
            break
        packets.append((pending[1], pending[4 : 4 + size]))
        pending = pending[4 + size :]
    return packets, pending


class Capture:
    def __init__(self, folder: Path, port: int, play: Path | None = None, echo: bool = False,
                 name: str = "media") -> None:
        self.folder, self.port, self.play, self.echo, self.name = folder / name, port, play, echo, name
        self._listener: asyncio.Server | None = None
        # A talk session waiting for the station: it takes the next link instead of the recorder.
        self.handler = None

    async def start(self) -> None:
        self.folder.mkdir(exist_ok=True)
        self._listener = await asyncio.start_server(self._take, "0.0.0.0", self.port)
        _LOGGER.info("%s capture listening on %d", self.name, self.port)

    async def stop(self) -> None:
        if self._listener:
            self._listener.close()

    async def _take(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")[0]
        if self.handler:
            handler, self.handler = self.handler, None
            _LOGGER.info("media: talk link from %s", peer)
            try:
                await handler(reader, writer)
            finally:
                writer.close()
            return
        name = self.folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{peer}.bin"
        got = b""
        _LOGGER.info("%s: connection from %s", self.name, peer)
        # Like EZVIZ's relay: one frame to the speaker for each frame from the microphone.
        playing = list(adts_frames(self.play.read_bytes())) if self.play and self.play.exists() else []
        silence = playing[-1] if playing else b""
        heard = 0
        pending = b""
        try:
            while len(got) < KEEP:
                chunk = await asyncio.wait_for(reader.read(4096), WAIT)
                if not chunk:
                    break
                pending += chunk
                while len(pending) >= 4 and pending[0] == 0x24:
                    size = int.from_bytes(pending[2:4], "big")
                    if len(pending) < 4 + size:
                        break
                    if pending[1] == AUDIO and playing:
                        heard += 1
                        lead = heard - 16  # about one second of silence first
                        writer.write(audio_packet(playing[lead] if 0 <= lead < len(playing) - 1 else silence))
                    pending = pending[4 + size :]
                if not got:
                    _LOGGER.info("%s: first bytes %s", self.name, chunk[:48].hex())
                    if self.echo and chunk[:2] == b"$\x01":  # experiment: hand the hello back
                        size = int.from_bytes(chunk[2:4], "big")
                        writer.write(chunk[: 4 + size])
                got += chunk
        except (TimeoutError, OSError):
            pass
        finally:
            if playing:
                _LOGGER.info("media: answered %d microphone frames", heard)
            name.write_bytes(got)
            _LOGGER.info("%s: %d bytes from %s kept in %s", self.name, len(got), peer, name.name)
            writer.close()
