"""LBS and DAS listeners that sit between the doorbell and EZVIZ, or replace it.

bridge  every byte goes to EZVIZ and back; we only change the DAS address, so
        the device keeps talking through us, and record what is said.
local   EZVIZ is never contacted.
auto    bridge while EZVIZ answers, local while it does not.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import socket
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import ecdh
from .home import Home
from .media import Capture, audio_packet, read_packets
from .video import Video
from . import protocol as p

_LOGGER = logging.getLogger(__name__)
MAX_FRAME = 4 * 1024 * 1024
DIALOG_TIMEOUT = 15.0
CONNECT_TIMEOUT = 4.0
KEEPALIVE = 30
PROBE_EVERY = 60.0
LOOP_CALLS, LOOP_WINDOW = 8, 60.0  # more logins than this means something is wrong
RETRY_LOGIN = 600.0  # after asking for a full login in vain, leave the doorbell alone
# What EZVIZ pushes to the panel as soon as it connects. 1000/13433 carries the
# operation code, without which the panel refuses video over the LAN.
WELCOME = ("1100/1", "2000/1", "3000/1", "3999/1", "1000/13433")
TUNNEL = "/7002/7"  # the panel carries the outdoor station's own messages here
TIME_QUERY, TIME_ANSWER = (1100, 12319), (1100, 12320)
REBOOT = "1100/10369"
UNLOCK = "/operate/DoorLockMgr/RemoteUnlockReq"  # EZVIZ's unlock order, sent to the panel
UNLOCK_REPLY = "/operate_reply/DoorLockMgr/RemoteUnlockReq"
TALK = "/7002/20102"  # orders for the outdoor station's media (13057 talk, 13059 hang up)
TALK_REPLY = "/7002/20103"
MODES = ("bridge", "auto", "local", "hybrid")  # hybrid: EZVIZ logs in, we serve (experiment)


@dataclass
class Config:
    serial: str
    code: str
    address: str  # this host, as the doorbell reaches it
    mode: str = "bridge"
    data: Path = Path("data")
    upstream: str = "litedev.eu.ezvizlife.com"
    upstream_port: int = 8666
    dns: str = "1.1.1.1"  # asked directly: the home DNS points back at us
    lbs_port: int = 8666
    das_port: int = 8820
    reject_status: int = p.INVALID_KEY  # how we ask for a full login
    # Local mode, for experiments: recorded answers not to give. Names as in
    # welcome.json without "reply:", "*" for every answer, "welcome" for the pushes.
    skip: tuple = ()
    control_port: int = 8830  # on this host only: lets home software talk to the doorbell
    media_port: int = 0  # voice: the station opens its audio link here (0 = off; 8850 in the example)
    media_play: str = ""  # experiment: AAC (ADTS) file in the data folder to play into the link
    media_echo: bool = False  # experiment: hand the station's hello back
    alarm_port: int = 0  # local mode: the panel's alarm center is this host; what arrives is recorded (0 = off)
    video_port: int = 0  # live video from the panel as MPEG-PS, no EZVIZ account needed (0 = off)
    video_sub: bool = False  # the panel's low-resolution stream instead of the main one
    station: str = ""  # outdoor station serial; learned from the panel's messages when empty
    mqtt: dict | None = None  # {"host", "port", "username", "password", "prefix", "language"}: Home Assistant device

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")


@dataclass
class Session:
    """What the last LBS dialog agreed; the DAS connection that follows uses it."""

    key: bytes
    device_id: bytes | None
    target: tuple[str, int] | None  # EZVIZ's DAS, or None when we are the DAS


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes, bytes]:
    """Return ``(first byte, body, raw frame)``."""
    raw, length = await reader.readexactly(1), 0
    for shift in range(0, 28, 7):
        digit = await reader.readexactly(1)
        raw += digit
        length |= (digit[0] & 127) << shift
        if digit[0] < 128:
            break
    else:
        raise ValueError("bad frame length")
    if length > MAX_FRAME:
        raise ValueError("frame too large")
    body = await reader.readexactly(length)
    return raw[0], body, raw + body


async def resolve(name: str, dns: str) -> str:
    """Look up an A record on a given DNS server."""
    try:
        socket.inet_aton(name)
        return name
    except OSError:
        pass
    number = random.randrange(65536)
    query = struct.pack(">6H", number, 0x100, 1, 0, 0, 0)
    query += b"".join(bytes([len(x)]) + x.encode() for x in name.split(".")) + b"\0\0\1\0\1"
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        await loop.sock_connect(sock, (dns, 53))
        await loop.sock_sendall(sock, query)
        data = await asyncio.wait_for(loop.sock_recv(sock, 4096), CONNECT_TIMEOUT)
    if data[:2] != query[:2]:
        raise OSError("unexpected DNS answer")
    at = len(query)
    for _ in range(int.from_bytes(data[6:8], "big")):
        while data[at] and data[at] < 192:
            at += data[at] + 1
        at += 2 if data[at] else 1
        kind, _, _, size = struct.unpack(">HHIH", data[at : at + 10])
        at += 10
        if kind == 1:
            return socket.inet_ntoa(data[at : at + 4])
        at += size
    raise OSError(f"no address for {name}")


class Store:
    """Private files: the keys the doorbell already has, and the message log."""

    LOG_LIMIT = 20 * 1024 * 1024

    def __init__(self, folder: Path) -> None:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.keys, self.log = folder / "keys.json", folder / "messages.jsonl"
        self.welcome = folder / "welcome.json"

    def load(self) -> tuple[bytes | None, bytes | None, bytes | None]:
        """Master key, device id and, after a key exchange, EZVIZ's master key."""
        try:
            saved = json.loads(self.keys.read_text())
            cloud = saved.get("cloud_master")
            return saved["master"].encode(), saved["device_id"].encode(), cloud.encode() if cloud else None
        except FileNotFoundError:
            return None, None, None
        except (ValueError, KeyError, AttributeError):
            _LOGGER.warning("keys.json is damaged; the doorbell will be asked to log in again")
            return None, None, None

    def save(self, master: bytes, device_id: bytes, cloud_master: bytes | None = None) -> None:
        keys = {"master": master.decode(), "device_id": device_id.decode()}
        if cloud_master:
            keys["cloud_master"] = cloud_master.decode()
        self._write(self.keys, keys)

    def load_session(self) -> bytes | None:
        """The session key EZVIZ last gave; the HP7 bases its LAN video key on it."""
        try:
            value = json.loads(self.keys.read_text()).get("session")
        except (FileNotFoundError, ValueError, AttributeError):
            return None
        return value.encode() if value else None

    def save_session(self, session: bytes) -> None:
        try:
            keys = json.loads(self.keys.read_text())
        except (FileNotFoundError, ValueError):
            return  # keys come first
        mark = hashlib.sha256(session).hexdigest()[:8]  # tells values apart without keeping them
        keys["session"], keys["seen"] = session.decode(), (keys.get("seen", []) + [mark])[-20:]
        self._write(self.keys, keys)

    def load_welcome(self) -> dict:
        try:
            return json.loads(self.welcome.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def keep_welcome(self, name: str, message: p.Message) -> None:
        """Remember something EZVIZ said, to say it again in local mode."""
        saved = self.load_welcome()
        saved[name] = {"topic": message.topic, "meta": message.meta, "body": message.body.hex()}
        self._write(self.welcome, saved)

    def keep_value(self, name: str, value: object) -> None:
        saved = self.load_welcome()
        saved[name] = value
        self._write(self.welcome, saved)

    def keep_unread(self, dialog: list[str]) -> None:
        """Keep the last login we could not follow (still encrypted)."""
        self._write(self.keys.with_name("unread.json"), dialog)

    @staticmethod
    def _write(path: Path, value: object) -> None:
        temporary = path.with_suffix(".tmp")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            json.dump(value, file)
        os.replace(temporary, path)

    def record(self, sender: str, message: p.Message) -> None:
        if self.log.exists() and self.log.stat().st_size > self.LOG_LIMIT:
            os.replace(self.log, self.log.with_suffix(".old"))
        try:
            body = {"text": message.body.rstrip(b"\0").decode("utf-8")}
        except UnicodeDecodeError:
            body = {"hex": message.body.hex()}
        line = {"time": time.strftime("%F %T"), "from": sender, "topic": message.topic, "meta": message.meta} | body
        with os.fdopen(os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as file:
            file.write(json.dumps(line, ensure_ascii=False) + "\n")


class Server:
    """Serve one doorbell. ``on_message(sender, message)`` sees every message."""

    def __init__(self, config: Config, on_message: Callable[[str, p.Message], None] | None = None) -> None:
        self.config = config
        self.shared = p.share_key(config.serial, config.code)
        self.store = Store(config.data)
        self.master, self.device_id, self.cloud_master = self.store.load()
        self.session: Session | None = None
        self.connected: str | None = None  # "bridge" / "local" while the doorbell is online
        self._on_message = on_message
        self._asked = float("-inf")  # when we last asked for a full login
        self._gave_up = float("-inf")  # when a translated login last failed
        self._calls: deque[float] = deque(maxlen=LOOP_CALLS)
        self._pending: dict = {}  # sequence number -> the doorbell's open question
        self._listeners: list[asyncio.Server] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._device: tuple[asyncio.StreamWriter, bytes] | None = None  # the doorbell's DAS link
        self._listeners_events: set[asyncio.StreamWriter] = set()
        self._unlock_reply: asyncio.Future | None = None
        self._talk_reply: tuple[int, asyncio.Future] | None = None  # (Seq, future) of a talk order
        self._learn_unlock_from_records()
        self._learn_talk_from_records()
        self.home = Home(config.serial, unlock=lambda lock: self.unlock(lock, "Home Assistant"),
                         reboot=self.reboot, **config.mqtt) if config.mqtt else None
        self._capture = Capture(config.data, config.media_port, config.data / config.media_play if config.media_play else None,
                                config.media_echo) if config.media_port else None
        self._alarms = Capture(config.data, config.alarm_port, name="alarm") if config.alarm_port else None
        saved = self.store.load_welcome()
        self.station = config.station or saved.get("station") or self._station_from_records()
        self.panel_address: str | None = saved.get("panel_address")
        self._video = Video(config.video_port, lambda: (self.panel_address, self.station, self.store.load_session()),
                            config.video_sub) if config.video_port else None

    async def start(self) -> None:
        for handler, port in ((self._lbs, self.config.lbs_port), (self._das, self.config.das_port)):
            self._listeners.append(await asyncio.start_server(self._guard(handler), "0.0.0.0", port))
        if self.config.control_port:
            self._listeners.append(await asyncio.start_server(
                self._guard(self._control), "127.0.0.1", self.config.control_port))
        for capture in (self._capture, self._alarms, self._video):
            if capture:
                await capture.start()
        if self.home:
            await self.home.start()
        _LOGGER.info("mode %s, listening on %d and %d", self.config.mode, self.config.lbs_port, self.config.das_port)

    async def stop(self) -> None:
        for listener in self._listeners:
            listener.close()
        for capture in (self._capture, self._alarms, self._video):
            if capture:
                await capture.stop()
        if self.home:
            await self.home.stop()
        for writer in list(self._writers):
            writer.close()
        self._listeners.clear()

    def _guard(self, handler):
        async def run(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self._writers.add(writer)
            try:
                await handler(reader, writer)
            except (OSError, EOFError, TimeoutError) as err:
                _LOGGER.info("%s closed: %r", handler.__name__, err)
            except (ValueError, IndexError, KeyError) as err:
                _LOGGER.warning("%s: unexpected data: %s", handler.__name__, err)
            finally:
                self._writers.discard(writer)
                writer.close()
        return run

    async def _open_upstream(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        host = await resolve(self.config.upstream, self.config.dns)
        return await asyncio.wait_for(
            asyncio.open_connection(host, self.config.upstream_port), CONNECT_TIMEOUT)

    # ------------------------------------------------------------------- LBS
    async def _lbs(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(DIALOG_TIMEOUT):
            first, body, raw = await read_frame(reader)
            if first >> 4 == p.PINGREQ and self.config.mode == "local":
                await self._lbs_pings(reader, writer)  # the panel checks every few minutes that we are there
                return
            _LOGGER.info("LBS: call from %s, command %d", writer.get_extra_info("peername")[0], first >> 4)
            ours = self._is_ours(first >> 4, body)
            if self.config.mode != "local":
                try:
                    upstream = await self._open_upstream()
                except (OSError, TimeoutError) as err:
                    if self.config.mode == "bridge":
                        raise
                    _LOGGER.warning("EZVIZ does not answer (%r): serving locally", err)
                else:
                    await self._lbs_bridge(reader, writer, *upstream, (first, body, raw), ours)
                    return
            if not ours:
                _LOGGER.warning("ignoring a device that is not ours")
                return
            await self._lbs_local(reader, writer, first, body)

    @staticmethod
    async def _lbs_pings(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer the panel's LBS keep-alive pings (MQTT PINGREQ) until it hangs up."""
        while True:
            writer.write(p.frame(p.PINGRESP, b""))
            await writer.drain()
            try:
                first, _, _ = await asyncio.wait_for(read_frame(reader), DIALOG_TIMEOUT - 5)
            except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
                return  # the panel hung up or stays quiet: it calls again later
            if first >> 4 != p.PINGREQ:
                return

    def _is_ours(self, command: int, body: bytes) -> bool:
        try:
            name = p.hello_serial(command, body)
        except (ValueError, IndexError):
            name = ""
        if name == self.config.serial:
            return True
        # Never silent, and enough to fix the parser without printing the serial.
        inside = self.config.serial.encode() in body
        _LOGGER.warning("LBS: command %d announces another name (%d characters, header %s, %d bytes, ours inside: %s)",
                        command, len(name), body[:5].hex(), len(body), inside)
        return inside

    async def _lbs_bridge(self, reader, writer, up_reader, up_writer, hello: tuple, ours: bool) -> None:
        shake = p.Handshake(self.config.serial, self.shared, self.master, self.device_id)
        first, body, raw = hello
        dialog: list[str] = []
        translator = None
        now = time.monotonic()
        if len(self._calls) == LOOP_CALLS and now - self._calls[0] < LOOP_WINDOW:
            self._gave_up = now
        self._calls.append(now)
        if ours and now - self._gave_up <= RETRY_LOGIN:
            _LOGGER.warning("stepping aside: relaying without reading")
            ours = False
        if ours and (ecdh.is_hello(first >> 4, body)
                     or (first >> 4 == p.REFRESH_I and self.cloud_master)):
            translator = ecdh.Translator(
                self.config.serial, self.shared, self.master, self.cloud_master, self.device_id)
        self._writers.add(up_writer)
        try:
            if ours and first >> 4 == p.REFRESH_I and self._challenge(body) is None:
                # We cannot follow a renewal without its key. This answer makes
                # the doorbell log in from scratch, with EZVIZ, through us.
                if time.monotonic() - self._asked > RETRY_LOGIN:
                    self._asked = time.monotonic()
                    _LOGGER.info("asking the doorbell for a full login, to learn its keys")
                    writer.write(p.refresh_reject(self.config.reject_status))
                    await writer.drain()
                    return
                _LOGGER.warning("the doorbell did not log in again: relaying without reading")
                ours, translator = False, None
            sender = True  # the dialog is strictly turn by turn, except after REFRESH_II
            while True:
                command = first >> 4
                dialog.append(("doorbell " if sender else "cloud ") + raw.hex())
                _LOGGER.info("LBS: command %d from the %s", command, "doorbell" if sender else "cloud")
                if not sender:  # EZVIZ's headers, to imitate them in local mode
                    _LOGGER.info("LBS: cloud header %d: %s (%d bytes, flags %d)",
                                 command, body[:5 if command == p.AUTH_II else 4].hex(), len(body), first & 15)
                if translator:
                    try:
                        raw = self._translate(translator, first, body, raw)
                    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as err:
                        if command == p.AUTH_I:  # nothing changed yet: just relay
                            _LOGGER.error("cannot open the doorbell's key (%s): wrong device code?", err)
                            translator, ours = None, False
                        else:  # keys are already swapped: drop, and stay out next time
                            self._gave_up = time.monotonic()
                            _LOGGER.error("could not translate LBS command %d (%s): stepping aside", command, err)
                            return
                elif ours:
                    raw = self._follow(shake, command, body, raw)
                (up_writer if sender else writer).write(raw)
                await (up_writer if sender else writer).drain()
                if command == p.DAS_ANSWER:
                    return
                if command != p.REFRESH_III:
                    sender = not sender
                first, body, raw = await read_frame(reader if sender else up_reader)
        finally:
            if dialog and not (translator or shake).session_key:
                self.store.keep_unread(dialog)
                _LOGGER.warning("LBS: could not read this login; kept in unread.json to study it")
            self._writers.discard(up_writer)
            up_writer.close()

    def _challenge(self, body: bytes) -> int | None:
        """Decrypt the renewal challenge, which proves we share the key."""
        device_id, secret = p.refresh_request(body)
        if self.master is None or device_id != self.device_id:
            return None
        try:
            plain = p.decrypt(self.master, secret)
        except ValueError:
            return None
        return plain[0] if len(plain) == 1 else None

    def _follow(self, shake: p.Handshake, command: int, body: bytes, raw: bytes) -> bytes:
        """Learn from a relayed frame. Never stops the relay: on doubt, pass it as is."""
        try:
            shake.feed(command, body)
            if shake.code_ok is False:
                if command == p.AUTH_I:
                    _LOGGER.error("the device code does not match: relaying without reading")
                return raw
            if shake.session_key and shake.master and shake.device_id and command in (
                    p.AUTH_IV_KNOWN, p.AUTH_IV_NEW, p.REFRESH_II):
                self._learn(shake.master, shake.device_id)
            if command == p.DAS_ANSWER and shake.session_key:
                return self._redirect(raw[0], body, shake.session_key, shake.device_id)
        except (ValueError, KeyError, IndexError, TypeError) as err:
            _LOGGER.warning("could not read LBS command %d (%s): relayed untouched", command, err)
        return raw

    def _translate(self, translator: ecdh.Translator, first: int, body: bytes, raw: bytes) -> bytes:
        command = first >> 4
        if command == p.DAS_ANSWER:
            return self._redirect(first, body, translator.session_key, translator.device_id)
        passed = translator.translate(command, body)
        if translator.session_key and command in (p.AUTH_IV_NEW, p.REFRESH_II):
            self._learn(translator.master, translator.device_id, translator.cloud_master)
            self.store.save_session(translator.session_key)
        return p.frame(command, passed, first & 15)

    def _redirect(self, first: int, body: bytes, session: bytes, device_id: bytes | None) -> bytes:
        """Point the doorbell's DAS connection at us, remembering EZVIZ's."""
        das = p.das_info(body, session)["DasInfo"]
        self.store.keep_value("das", p.das_info(body, session))  # to answer like EZVIZ in local mode
        _LOGGER.info("EZVIZ's DAS answer: %s", p.decrypt(session, body[4:]).decode().replace(self.config.serial, "<serial>"))
        rewritten = p.das_redirect(body, session, self.config.address, self.config.das_port, first & 15)
        self.session = Session(session, device_id, (das["Address"], das["Port"]))
        _LOGGER.info("EZVIZ accepted the doorbell; its DAS port is %d", das["Port"])
        return rewritten

    def _learn(self, master: bytes, device_id: bytes, cloud_master: bytes | None = None) -> None:
        if (master, device_id, cloud_master) != (self.master, self.device_id, self.cloud_master):
            self.master, self.device_id, self.cloud_master = master, device_id, cloud_master
            self.store.save(master, device_id, cloud_master)

    async def _lbs_local(self, reader, writer, first: int, body: bytes) -> None:
        serial = self.config.serial
        session = self.store.load_session() if self.cloud_master else None
        if session:
            _LOGGER.info("reusing the session key EZVIZ gave last")
        session = session or p.new_session_key()

        async def say(raw: bytes) -> bytes:
            writer.write(raw)
            await writer.drain()
            nonlocal first
            first, answer, _ = await read_frame(reader)
            return answer

        if first >> 4 == p.REFRESH_I:
            challenge = self._challenge(body)
            if challenge is None:
                _LOGGER.info("unknown keys: asking the doorbell for a full login")
                writer.write(p.refresh_reject(self.config.reject_status))
                await writer.drain()
                return
            mine = os.urandom(1)
            body = await say(p.refresh_accept(self.master, challenge, mine[0], session))
            if first >> 4 != p.REFRESH_III or p.decrypt(self.master, body[3:]) != mine:
                raise ValueError("renewal not confirmed")
        elif ecdh.is_hello(first >> 4, body):
            key = ecdh.point_key(self.shared)
            try:
                point = ecdh.unseal(key, body[8 + body[7] :])
            except ValueError:
                _LOGGER.error("the device code does not match: login refused")
                return
            private, ours = ecdh.keypair()
            master = ecdh.agree(private, point)
            body = await say(p.frame(p.AUTH_II, p.VERSION + bytes(2) + ecdh.seal(key, ours), first & 15))
            if first >> 4 != p.AUTH_III_NEW:
                raise ValueError("login interrupted")
            device_id = ecdh.device_answer(serial, master, body)
            writer.write(p.frame(p.AUTH_IV_NEW, ecdh.build_answer(
                serial, master, b"\x01\0\0\0", device_id, session), first & 15))
            await writer.drain()
            # Marks a key-exchange device; EZVIZ will ask it to log in again.
            self._learn(master, device_id, master)
        elif first >> 4 == p.AUTH_I:
            shake = p.Handshake(serial, self.shared)
            shake.feed(p.AUTH_I, body)
            if not shake.code_ok:
                _LOGGER.error("the device code does not match: login refused")
                return
            r1, r2 = shake.randoms, os.urandom(1)
            body = await say(p.auth_ii(serial, self.shared, r1[0], r2[0]))
            known = first >> 4 == p.AUTH_III_KNOWN
            if not known and first >> 4 != p.AUTH_III_NEW:
                raise ValueError("login interrupted")
            if body[-32:] != p.sign(serial.encode() + r2 + body[3:4], self.shared):
                raise ValueError("bad login signature")
            randoms = r1 + r2 + body[3:4] + os.urandom(1)
            # Keep the identity EZVIZ gave the doorbell, so it can go back.
            device_id = body[5:37] if known else self.device_id or p.new_device_id()
            writer.write(p.auth_iv(serial, self.shared, randoms, session, None if known else device_id))
            await writer.drain()
            self._learn(p.master_key(randoms, self.shared), device_id)
        else:
            raise ValueError(f"unexpected first LBS command {first >> 4}")
        if first >> 4 != p.DAS_ASK:
            first, body, _ = await read_frame(reader)
        if first >> 4 != p.DAS_ASK or json.loads(p.decrypt(session, body[3:])).get("Type") != "DAS":
            raise ValueError("expected a DAS lookup")
        self.session = Session(session, self.device_id, None)
        info = self.store.load_welcome().get("das") or {"Type": "DAS", "Result": 0, "DasInfo": {
            "Address": "", "Domain": self.config.address, "ServerID": "hp7_local", "Port": 0, "UdpPort": 6800}}
        info["DasInfo"].update(Address=self.config.address, Port=self.config.das_port)
        # The HP7 refuses the header older devices get; this is the one EZVIZ sends it.
        head = b"\x01\0\0\0" if self.cloud_master else p.VERSION + b"\0"
        writer.write(p.frame(p.DAS_ANSWER, head + p.encrypt(session, json.dumps(info, separators=(",", ":")).encode())))
        await writer.drain()

    # ------------------------------------------------------------------- DAS
    async def _das(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        first, body, raw = await asyncio.wait_for(read_frame(reader), DIALOG_TIMEOUT)
        if first >> 4 != p.CONNECT:
            raise ValueError("expected CONNECT")
        session = self.session
        if self.config.mode == "hybrid" and session is not None:
            session = Session(session.key, session.device_id, None)
        # A bridge does not judge who is calling: EZVIZ does that.
        if session is not None and session.target is not None:
            self._describe(body, session)
        if session is not None and session.target is None:
            client, user, will = p.connect_info(body)
            if user != self.config.serial or client not in (b"", session.device_id):  # the HP7 sends none
                _LOGGER.warning("DAS: unexpected identity (serial matches: %s, id matches: %s)",
                                user == self.config.serial, client == session.device_id)
                session = None
            else:
                try:  # only the doorbell can encrypt its own description
                    json.loads(p.decrypt(session.key, will or b"").rstrip(b"\0"))
                except ValueError:
                    _LOGGER.warning("DAS: cannot read the doorbell's description")
                    session = None
        if session is None:
            _LOGGER.info("DAS: asking the doorbell to log in again")
            writer.write(frame_connack(p.REAUTHENTICATE))
            await writer.drain()
            return
        kind = "local" if session.target is None else "bridge"
        self.connected = kind
        self._device = (writer, session.key)
        address = writer.get_extra_info("peername")[0]
        if address != self.panel_address:
            self.panel_address = address
            self.store.keep_value("panel_address", address)
        if self.home:
            self.home.set_link(kind)
        _LOGGER.info("doorbell online (%s)", kind)
        try:
            if session.target is None:
                self.session = None  # one connection per key
                await self._das_local(reader, writer, session)
            else:
                await self._das_bridge(reader, writer, session, raw)
        finally:
            self.connected = None
            if self._device and self._device[0] is writer:
                self._device = None
                if self.home:
                    self.home.set_link(None)
            _LOGGER.info("doorbell offline")

    async def send(self, topic: str, meta: dict, body: bytes) -> bool:
        """Push a message to the doorbell; ``topic`` without the serial, or a full one starting with /."""
        if not self._device:
            return False
        writer, key = self._device
        writer.write(p.replay(topic if topic.startswith("/") else f"/{self.config.serial}/{topic}", key, meta, body))
        await writer.drain()
        _LOGGER.info("sent %s to the doorbell", topic)
        return True

    async def unlock(self, lock: int, user: str) -> dict:
        """Open lock ``lock`` (2 = door, as EZVIZ numbers it) the way EZVIZ asks the panel to."""
        saved = self.store.load_welcome().get("unlock")
        if not saved:
            return {"ok": False, "error": "no unlock order learned yet: open once through EZVIZ in bridge mode"}
        body = json.loads(bytes.fromhex(saved["body"]))
        body["data"]["unLockInfo"].update(lockNo=lock, userName=user)
        meta = saved["meta"] | {"Seq": random.randint(1 << 24, 1 << 30)}
        self._unlock_reply = asyncio.get_running_loop().create_future()
        try:
            if not await self.send(saved["topic"], meta, json.dumps(body, separators=(",", ":")).encode()):
                return {"ok": False, "error": "doorbell not connected"}
            reply = await asyncio.wait_for(self._unlock_reply, 8)
        except TimeoutError:
            return {"ok": False, "error": "no answer from the doorbell"}
        finally:
            self._unlock_reply = None
        return {"ok": reply.get("status") == 200, "answer": reply}

    async def reboot(self) -> dict:
        """Restart the panel with the order EZVIZ uses; it is back in about 40 s."""
        if self._talk_reply or (self._capture and self._capture.handler):
            return {"ok": False, "error": "a voice call is in progress"}
        meta = {"CmdVer": "2.0", "Seq": random.randint(1 << 24, 1 << 30), "isCrypto": 0, "IsCompressed": 0}
        body = ('<?xml version="1.0" encoding="utf-8"?>\n<Request><OperationCode>ABCDEFG</OperationCode>'
                "<SysOp>REBOOT</SysOp><Delay>1</Delay></Request>")
        if not await self.send(REBOOT, meta, body.encode()):
            return {"ok": False, "error": "doorbell not connected"}
        return {"ok": True}

    def _announce(self, message: p.Message) -> None:
        """Turn what the doorbell reports into events for home software."""
        event = doorbell_event(message)
        if event is None:
            return
        if event["event"] == "unlock_answer" and self._unlock_reply and not self._unlock_reply.done():
            self._unlock_reply.set_result(event["answer"])
        _LOGGER.info("event: %s", {k: v for k, v in event.items() if k != "answer"})
        if self.home:
            self.home.event(event)
        line = json.dumps(event).encode() + b"\n"
        for writer in list(self._listeners_events):
            writer.write(line)

    def _learn_unlock_from_records(self) -> None:
        """An unlock seen before this version was recorded but not kept: keep the last one."""
        if "unlock" in self.store.load_welcome():
            return
        last = None
        try:
            with self.store.log.open() as file:
                for line in file:
                    if UNLOCK in line:
                        item = json.loads(line)
                        if item.get("from") == "cloud" and item["topic"].endswith(UNLOCK):
                            last = item
        except (OSError, ValueError, AttributeError):
            return
        if last:
            self.store.keep_value("unlock", {"topic": last["topic"], "meta": last["meta"],
                                             "body": last["text"].encode().hex()})

    def _station_from_records(self) -> str | None:
        """The outdoor station's serial, from what the panel said before this version."""
        try:
            with self.store.log.open() as file:
                for line in file:
                    if "childdevid" in line:
                        found = re.search(r'"childdevid":\s*"([A-Z0-9]{6,16})"', json.loads(line).get("text", ""))
                        if found:
                            return found[1]
        except (OSError, ValueError):
            pass
        return None

    def _learn_talk_from_records(self) -> None:
        """Keep the last talk order EZVIZ sent, if it was recorded before this version."""
        if "talk" in self.store.load_welcome():
            return
        last = None
        try:
            with self.store.log.open() as file:
                for line in file:
                    if '13057' in line and TALK in line:
                        item = json.loads(line)
                        if item.get("from") == "cloud" and item["topic"].endswith(TALK):
                            last = item
        except (OSError, ValueError, AttributeError):
            return
        if last:
            self.store.keep_value("talk", {"topic": last["topic"], "meta": last["meta"],
                                           "body": last["text"].encode().hex()})

    async def _talk_order(self, saved: dict, command: int, xml: str) -> tuple[int, bool]:
        """Send one media order (13057 / 13059) to the station, shaped like EZVIZ's."""
        raw = bytes.fromhex(saved["body"])
        size = int.from_bytes(raw[:4], "big")
        head = json.loads(raw[4 : 4 + size]) | {"cmd": command, "contextlen": len(xml.encode())}
        head = json.dumps(head, separators=(",", ":")).encode() + b"\n"
        number = random.randint(1 << 24, 1 << 30)
        sent = await self.send(saved["topic"], saved["meta"] | {"Seq": number},
                               len(head).to_bytes(4, "big") + head + xml.encode())
        return number, sent

    async def talk(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Voice with the street, all at home.

        After {"op": "talk"} the client gets one JSON line, then both sides send AAC-LC
        16 kHz ADTS frames, each after a 2-byte length: the street's microphone to the
        client, and the client's frames to the street. One frame is sent back per frame
        received, as EZVIZ's relay does. Closing the link hangs up.
        """
        async def answer(value: dict) -> None:
            writer.write(json.dumps(value).encode() + b"\n")
            await writer.drain()

        saved = self.store.load_welcome().get("talk")
        if not self._capture:
            return await answer({"ok": False, "error": "media_port is off"})
        if not saved:
            return await answer({"ok": False, "error": "no talk order learned yet: talk once through EZVIZ in bridge mode"})
        if self._capture.handler or self._talk_reply:
            return await answer({"ok": False, "error": "busy"})
        xml = bytes.fromhex(saved["body"])[4:].split(b"\n", 1)[1].decode()
        old = re.search(r'SessionID="([^"]*)"', xml)[1]
        prefix, _, tail = old.rpartition(":")
        session_id = (prefix + ":" if prefix else "") + "".join(random.choice("0123456789abcdef") for _ in tail)
        address, port = self.config.address, self.config.media_port
        xml = re.sub(r"<MediaServerInfo [^>]*/>", f'<MediaServerInfo Address="{address}" Port="{port}" '
                     f'Domain="{address}" PortEx="{port}" SessionID="{session_id}" />', xml)
        xml = re.sub(r"\s*<TransEncryption [^>]*/>", "", xml)  # plain audio: nobody else is in between
        xml = re.sub(r"<Timestamp>\d+</Timestamp>", f"<Timestamp>{int(time.time() * 1000)}</Timestamp>", xml)
        loop = asyncio.get_running_loop()
        linked: asyncio.Future = loop.create_future()
        done = asyncio.Event()
        ready = asyncio.Event()  # the client has its answer line: audio may follow
        opened = False

        async def take(station_reader, station_writer) -> None:
            linked.set_result(station_writer)
            await relay(station_reader, station_writer)

        async def relay(station_reader, station_writer) -> None:
            sent = heard = 0
            await ready.wait()
            if not opened:
                return

            async def to_station() -> None:
                nonlocal sent
                while True:
                    size = int.from_bytes(await reader.readexactly(2), "big")
                    station_writer.write(audio_packet(await reader.readexactly(size)))
                    await station_writer.drain()
                    sent += 1

            async def to_client() -> None:
                nonlocal heard
                pending = b""
                while chunk := await asyncio.wait_for(station_reader.read(4096), 10):
                    packets, pending = read_packets(pending + chunk)
                    for channel, payload in packets:
                        if channel == 2 and len(payload) > 4:
                            writer.write(len(payload[4:]).to_bytes(2, "big") + payload[4:])
                            heard += 1
                    await writer.drain()

            tasks = [asyncio.ensure_future(to_station()), asyncio.ensure_future(to_client())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                _LOGGER.info("talk: %d frames from the street, %d to it", heard, sent)
                done.set()

        self._capture.handler = take
        session = None
        try:
            self._talk_reply = (0, loop.create_future())  # before sending: the answer comes in milliseconds
            _, sent = await self._talk_order(saved, 13057, xml)
            if not sent:
                return await answer({"ok": False, "error": "doorbell not connected"})
            reply = await asyncio.wait_for(self._talk_reply[1], 8)
            found = re.search(rb"<Session>(\d+)</Session>", reply)
            result = re.search(rb"<Result>(-?\d+)</Result>", reply)
            session = found and found[1].decode()
            if not session or (result and result[1] != b"0"):
                return await answer({"ok": False, "error": "the station refused", "result": result and int(result[1])})
            await asyncio.wait_for(asyncio.shield(linked), 8)
            _LOGGER.info("talk: session %s open", session)
            await answer({"ok": True, "session": int(session)})
            opened = True
            ready.set()
            await done.wait()
        except TimeoutError:
            await answer({"ok": False, "error": "no answer from the station"})
        finally:
            ready.set()  # lets a waiting relay finish if the call never opened
            self._talk_reply = None
            self._capture.handler = None
            if linked.done():
                linked.result().close()
            if session:
                code = re.search(r"<OperationCode>([^<]*)", xml)
                await self._talk_order(saved, 13059, '<?xml version="1.0" encoding="utf-8"?>\n<Request>\n'
                                       f'\t<OperationCode>{code[1] if code else ""}</OperationCode>\n'
                                       f'\t<Session>{session}</Session>\n</Request>\n')
                _LOGGER.info("talk: hung up session %s", session)

    async def _control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One JSON request per line: {"op": "state"} or {"op": "send", "topic", "meta", "body" (hex)}."""
        line = await asyncio.wait_for(reader.readline(), DIALOG_TIMEOUT)
        try:
            ask = json.loads(line)
            if ask.get("op") == "send":
                answer = {"ok": await self.send(ask["topic"], ask.get("meta") or {}, bytes.fromhex(ask["body"]))}
            elif ask.get("op") == "reboot":
                answer = await self.reboot()
            elif ask.get("op") == "unlock":
                answer = await self.unlock(int(ask.get("lock", 2)), str(ask.get("user", "Home")))
            elif ask.get("op") == "events":
                self._listeners_events.add(writer)
                writer.write(json.dumps({"ok": True}).encode() + b"\n")
                await writer.drain()
                try:
                    await reader.read()  # until the listener goes away
                finally:
                    self._listeners_events.discard(writer)
                return
            elif ask.get("op") == "talk":
                await self.talk(reader, writer)
                return
            elif ask.get("op") == "state":
                answer = {"ok": True, "connected": self.connected}
            else:
                answer = {"ok": False, "error": "unknown op"}
        except (ValueError, KeyError, TypeError) as err:
            answer = {"ok": False, "error": str(err)}
        writer.write(json.dumps(answer).encode() + b"\n")
        await writer.drain()

    def _learn_reply(self, sender: str, name: str, message: p.Message) -> None:
        """In the bridge, note what EZVIZ pushes and how it answers each question."""
        if self.connected != "bridge":
            return
        number = message.meta.get("Seq")
        if sender == "device":
            if number and not name.endswith("/%d/%d" % TIME_QUERY):
                self._pending[number] = question(name, message)
                while len(self._pending) > 64:
                    del self._pending[next(iter(self._pending))]
        elif name in WELCOME:
            self.store.keep_welcome(name, message)
        elif number in self._pending:
            self.store.keep_welcome("reply:" + self._pending.pop(number), message)
        elif number == 0 and (match := re.fullmatch(r"(\d+)/(\d+)", name)):
            # Some answers carry no number: they go to the command just below.
            asked = "/%s/%d" % (match[1], int(match[2]) - 1)
            for key, value in list(self._pending.items()):
                if value == asked:
                    del self._pending[key]
                    self.store.keep_welcome("reply:" + asked, message)
                    break

    def _describe(self, body: bytes, session: Session) -> None:
        """Say how a doorbell identifies itself, without printing who it is."""
        try:
            client, user, will = p.connect_info(body)
        except (ValueError, IndexError) as err:
            _LOGGER.info("DAS identity: unknown layout (%s)", err)
            return
        try:
            json.loads(p.decrypt(session.key, will or b"").rstrip(b"\0"))
            readable = True
        except ValueError:
            readable = False
        _LOGGER.info(
            "DAS identity: user is serial %s (length %d, contains it %s), client is device id %s "
            "(length %d), will %d bytes readable %s", user == self.config.serial, len(user),
            self.config.serial in user, client == session.device_id, len(client), len(will or b""), readable)

    async def _das_bridge(self, reader, writer, session: Session, raw: bytes) -> None:
        up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*session.target), CONNECT_TIMEOUT)
        self._writers.add(up_writer)

        shown: set = set()

        async def relay(source, target, sender: str) -> None:
            while True:
                first, body, data = await read_frame(source)
                target.write(data)
                await target.drain()
                kind = first >> 4
                # How each side frames things (no content), to imitate EZVIZ locally.
                if (sender, first) not in shown and kind != p.CONNECT:
                    shown.add((sender, first))
                    sample = data.hex() if kind != p.PUBLISH else data[:1].hex()
                    _LOGGER.info("DAS frame from the %s: type %d flags %d: %s", sender, kind, first & 15, sample[:80])
                self._read(sender, first, body, session.key)

        try:
            up_writer.write(raw)
            await up_writer.drain()
            tasks = {asyncio.create_task(relay(reader, up_writer, "device")),
                     asyncio.create_task(relay(up_reader, writer, "cloud"))}
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._writers.discard(up_writer)
            up_writer.close()

    async def _das_local(self, reader, writer, session: Session) -> None:
        serial = self.config.serial
        writer.write(frame_connack(0))
        await writer.drain()
        watch = asyncio.create_task(self._return_to_cloud(writer)) if self.config.mode == "auto" else None
        try:
            while True:
                first, body, _ = await asyncio.wait_for(read_frame(reader), KEEPALIVE * 3)
                kind = first >> 4
                if kind == p.SUBSCRIBE:
                    writer.write(p.suback(body))
                    saved = {} if "welcome" in self.config.skip else self.store.load_welcome()
                    for name in WELCOME:
                        if name in saved:
                            body = at_home(name, bytes.fromhex(saved[name]["body"]), self.config.address,
                                           self.config.alarm_port)
                            writer.write(p.replay(f"/{serial}/{name}", session.key, saved[name]["meta"], body))
                    _LOGGER.info("sent %d welcome messages", sum(name in saved for name in WELCOME))
                    writer.write(p.publish(f"/{serial}/1000/1", session.key, 0,
                                           json.dumps({"KeepAlive": {"Interval": KEEPALIVE}}), "2.0"))
                elif kind == p.PINGREQ:
                    writer.write(b"\xd0\0")
                elif kind == p.DISCONNECT:
                    return
                elif kind == p.PUBLISH:
                    message = self._read("device", first, body, session.key)
                    if message and message.packet_id:
                        writer.write(bytes([0x40 | first & 15, 2]) + message.packet_id)  # as EZVIZ does
                    if message and message.meta.get("Seq"):
                        name = message.topic.removeprefix(f"/{serial}/")
                        asked = question(name, message)
                        reply = self.store.load_welcome().get("reply:" + asked)
                        if reply and ("*" in self.config.skip or any(s in asked for s in self.config.skip)):
                            reply = None
                        if reply:
                            meta = reply["meta"]
                            if meta.get("Seq"):  # numbered answers take the question's number
                                meta = meta | {"Seq": message.meta["Seq"]}
                            body = at_home("reply:" + asked, bytes.fromhex(reply["body"]), self.config.address)
                            writer.write(p.replay(reply["topic"], session.key, meta, body))
                    if message and message.topic.endswith("/%d/%d" % TIME_QUERY):
                        writer.write(p.publish(
                            f"/{serial}/%d/%d" % TIME_ANSWER, session.key, int(message.meta.get("Seq") or 0),
                            '<?xml version="1.0" encoding="utf-8" ?><Response><Result>0</Result>'
                            f"<TimeStamp>{int(time.time())}</TimeStamp></Response>"))
                await writer.drain()
        finally:
            if watch:
                watch.cancel()

    async def _return_to_cloud(self, writer: asyncio.StreamWriter) -> None:
        """In auto mode, drop the local link once EZVIZ has answered twice in a row."""
        good = 0
        while good < 2:
            await asyncio.sleep(PROBE_EVERY)
            try:
                (await self._open_upstream())[1].close()
                good += 1
            except (OSError, TimeoutError):
                good = 0
        _LOGGER.info("EZVIZ is back: returning to the bridge")
        writer.close()

    def _read(self, sender: str, first: int, body: bytes, key: bytes) -> p.Message | None:
        """Decode, record and announce a message. Must never break the link."""
        if first >> 4 != p.PUBLISH:
            return None
        try:
            message = p.read_publish(first, body, key)
            self.store.record(sender, message)
            name = message.topic.removeprefix(f"/{self.config.serial}/")
            self._learn_reply(sender, name, message)
            if sender == "cloud" and message.topic.endswith(UNLOCK):
                self.store.keep_welcome("unlock", message)
            if sender == "device" and not self.config.station:
                found = re.search(rb'"childdevid":\s*"([A-Z0-9]{6,16})"', message.body)
                if found and found[1].decode() != self.station:
                    self.station = found[1].decode()
                    self.store.keep_value("station", self.station)
            if sender == "cloud" and message.topic.endswith(TALK) and re.search(rb'"cmd":\s*13057\b', message.body):
                self.store.keep_welcome("talk", message)
            if sender == "device" and message.topic.endswith(TALK_REPLY) and self._talk_reply:
                waiting = self._talk_reply[1]  # one talk at a time, so any answer is ours
                if re.search(rb'"cmd":\s*13058\b', message.body) and not waiting.done():
                    waiting.set_result(message.body)
            if sender == "device":
                self._announce(message)
            if self._on_message:
                self._on_message(sender, message)
            return message
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("could not read a message from the %s: %s", sender, err)
            return None


def at_home(name: str, body: bytes, address: str, alarm_port: int = 0) -> bytes:
    """A welcome message for local mode: nothing in it should send the panel back to EZVIZ.

    1100/1 turns the log upload off and makes the connectivity ping go to this host;
    2000/1 names this host as the alarm center when ``alarm_port`` is set; the answers
    to 1100/10381 (relay servers) and DeviceAuth/QueryToken (API host) name this host.
    """
    if name not in ("1100/1", "2000/1", "reply:1100/10381") and not name.endswith("DeviceAuth/QueryToken"):
        return body
    end = body[len(body.rstrip(b"\0")):]
    try:
        data = json.loads(body.rstrip(b"\0"))
    except ValueError:
        return body
    if name == "1100/1":
        if isinstance(data.get("DCLOG"), dict):
            data["DCLOG"]["Enable"] = 0
        if isinstance(data.get("IcmpIp"), dict):
            data["IcmpIp"]["addrList"] = [{"addr": address}]
    elif name == "2000/1":
        if alarm_port and isinstance(data.get("AlarmCenter"), dict):
            data["AlarmCenter"].update(Addr=address, Port=alarm_port)
    elif name == "reply:1100/10381":
        for server in data.get("ServerInfo") or []:
            server["Addr"] = address
    elif isinstance(data.get("data"), dict) and "host" in data["data"]:
        data["data"]["host"] = address
    return json.dumps(data, separators=(",", ":")).encode() + end


def question(name: str, message: p.Message) -> str:
    """Name of a question; inside the tunnel, also the command it carries."""
    if name != TUNNEL:
        return name
    inner = re.search(rb'"cmd":\s*(\d+)[^{}]*"domain":\s*(\d+)', message.body)
    return f"{name}:{int(inner[2])}/{int(inner[1])}" if inner else name


def doorbell_event(message: p.Message) -> dict | None:
    """Calls, detections and unlocks, from the outdoor station's tunnelled reports."""
    if message.topic.endswith(UNLOCK_REPLY):
        try:
            return {"event": "unlock_answer", "answer": json.loads(message.body)}
        except ValueError:
            return None
    if not message.topic.endswith(TUNNEL):
        return None
    found = re.search(rb'"cmd":\s*(\d+)[^{}]*"domain":\s*2000[^{}]*\}', message.body)
    if not found:
        return None
    try:
        data = json.loads(message.body[found.end():].rstrip(b"\0").decode("utf-8", "replace"))
    except ValueError:
        return None
    command = int(found[1])
    if command == 4673:
        return {"event": "call", "status": data.get("status"), "type": data.get("callType"),
                "time": data.get("timestamp")}
    if command == 4103:
        return {"event": "detected", "type": data.get("eventType")}
    if command == 4101:
        return {"event": "alarm", "type": data.get("alarmType"), "by": data.get("customType"),
                "time": data.get("timestamp")}
    return {"event": "other", "command": command}


def frame_connack(code: int) -> bytes:
    return bytes([0x20, 2, 1, code])
