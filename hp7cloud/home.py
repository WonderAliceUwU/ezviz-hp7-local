"""Home Assistant over MQTT: the doorbell appears as a device, with no cloud.

Publishes discovery for: open door / open gate buttons, an event entity
(calls, detections, alarms, unlock answers), a motion sensor, a ring sensor
and the link state (bridge / local / offline). A small MQTT 3.1.1 client,
so the server needs no extra package.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
from collections.abc import Awaitable, Callable

_LOGGER = logging.getLogger(__name__)
KEEPALIVE = 60
RETRY = 15.0
RING = re.compile(r"call|ring|bell|visitor", re.I)  # alarm types that mean someone rang (to confirm)
OPENED = re.compile(r"open(lock|gate)", re.I)
NAMES = {  # what Home Assistant shows; set "language" under "mqtt" in config.json
    "en": {"device": "Doorbell (local)", "door": "Open door", "gate": "Open gate", "events": "Events",
           "ring": "Ring", "motion": "Motion", "link": "Connection", "reboot": "Restart"},
    "es": {"device": "Portero (local)", "door": "Abrir puerta", "gate": "Abrir cancela", "events": "Avisos",
           "ring": "Timbre", "motion": "Movimiento", "link": "Conexión", "reboot": "Reiniciar"},
}


def _text(value: str | bytes) -> bytes:
    data = value.encode() if isinstance(value, str) else value
    return struct.pack(">H", len(data)) + data


def _packet(kind: int, body: bytes) -> bytes:
    size, length = len(body), b""
    while True:
        digit, size = size % 128, size // 128
        length += bytes([digit | (128 if size else 0)])
        if not size:
            return bytes([kind]) + length + body


def connect_packet(client: str, will: str, username: str = "", password: str = "") -> bytes:
    flags = 0x02 | 0x04 | 0x20  # clean session, will, will retained (QoS 0)
    payload = _text(client) + _text(will) + _text("offline")
    if username:
        flags |= 0x80
        payload += _text(username)
        if password:
            flags |= 0x40
            payload += _text(password)
    return _packet(0x10, _text("MQTT") + bytes([4, flags]) + struct.pack(">H", KEEPALIVE) + payload)


def publish_packet(topic: str, payload: str, retain: bool = False) -> bytes:
    return _packet(0x30 | int(retain), _text(topic) + payload.encode())


def subscribe_packet(topic: str) -> bytes:
    return _packet(0x82, b"\0\x01" + _text(topic) + b"\0")


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = (await reader.readexactly(1))[0]
    size = shift = 0
    while True:
        digit = (await reader.readexactly(1))[0]
        size |= (digit & 127) << shift
        shift += 7
        if not digit & 128:
            break
    return first, await reader.readexactly(size)


class Home:
    def __init__(self, serial: str, host: str, port: int = 1883, username: str = "", password: str = "",
                 unlock: Callable[[int], Awaitable[dict]] | None = None, prefix: str = "homeassistant",
                 language: str = "en", reboot: Callable[[], Awaitable[dict]] | None = None) -> None:
        self.serial, self.host, self.port = serial, host, port
        self.names = NAMES.get(language, NAMES["en"])
        self.username, self.password, self.prefix, self._unlock = username, password, prefix, unlock
        self._reboot = reboot
        self.base = f"hp7cloud/{serial}"
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self.link = "offline"

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._writer:
            self._writer.write(publish_packet(f"{self.base}/status", "offline", True))
            self._writer.close()

    # What the server tells us.
    def set_link(self, link: str | None) -> None:
        self.link = link or "offline"
        self._send(f"{self.base}/link", self.link, True)

    def event(self, event: dict) -> None:
        kind = event.get("event")
        detail = {k: v for k, v in event.items() if k not in ("event", "answer")}
        self._send(f"{self.base}/event", json.dumps({"event_type": kind, **detail}))
        what = str(event.get("type") or "")
        # Status 2 is a talk session we opened ourselves; what a real ring sends is still to confirm.
        if (kind == "call" and event.get("status") != 2) or (kind in ("alarm", "detected") and RING.search(what)):
            self._send(f"{self.base}/ring", "ON")
        elif kind in ("alarm", "detected") and not OPENED.search(what):
            self._send(f"{self.base}/motion", "ON")

    # MQTT.
    def _send(self, topic: str, payload: str, retain: bool = False) -> None:
        if self._writer:
            self._writer.write(publish_packet(topic, payload, retain))

    def discovery(self) -> dict[str, dict]:
        n = self.names
        device = {"identifiers": [f"hp7cloud_{self.serial}"], "name": n["device"],
                  "manufacturer": "EZVIZ", "model": "HP7 (ezviz-hp7-local)"}
        common = {"availability_topic": f"{self.base}/status", "device": device}
        uid = f"hp7cloud_{self.serial}"
        return {
            f"button/{uid}/door/config": common | {
                "name": n["door"], "unique_id": f"{uid}_door", "icon": "mdi:door-open",
                "command_topic": f"{self.base}/unlock/set", "payload_press": "2"},
            f"button/{uid}/gate/config": common | {
                "name": n["gate"], "unique_id": f"{uid}_gate", "icon": "mdi:gate-open",
                "command_topic": f"{self.base}/unlock/set", "payload_press": "1"},
            f"button/{uid}/reboot/config": common | {
                "name": n["reboot"], "unique_id": f"{uid}_reboot", "device_class": "restart",
                "entity_category": "config", "command_topic": f"{self.base}/reboot/set"},
            f"event/{uid}/events/config": common | {
                "name": n["events"], "unique_id": f"{uid}_events", "state_topic": f"{self.base}/event",
                "event_types": ["call", "detected", "alarm", "unlock_answer", "other"]},
            f"binary_sensor/{uid}/ring/config": common | {
                "name": n["ring"], "unique_id": f"{uid}_ring", "state_topic": f"{self.base}/ring",
                "device_class": "occupancy", "icon": "mdi:doorbell", "off_delay": 15},
            f"binary_sensor/{uid}/motion/config": common | {
                "name": n["motion"], "unique_id": f"{uid}_motion", "state_topic": f"{self.base}/motion",
                "device_class": "motion", "off_delay": 30},
            f"sensor/{uid}/link/config": common | {
                "name": n["link"], "unique_id": f"{uid}_link", "state_topic": f"{self.base}/link",
                "icon": "mdi:cloud-off-outline", "entity_category": "diagnostic"},
        }

    async def _run(self) -> None:
        while True:
            try:
                await self._session()
            except (OSError, asyncio.IncompleteReadError, TimeoutError, ValueError) as err:
                _LOGGER.warning("MQTT: %s; retrying in %.0f s", err or type(err).__name__, RETRY)
            self._writer = None
            await asyncio.sleep(RETRY)

    async def _session(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        try:
            writer.write(connect_packet(f"hp7cloud-{self.serial}", f"{self.base}/status",
                                        self.username, self.password))
            first, body = await asyncio.wait_for(read_packet(reader), 10)
            if first >> 4 != 2 or len(body) < 2 or body[1]:
                raise ValueError(f"broker refused (code {body[1] if len(body) > 1 else '?'})")
            self._writer = writer
            for topic, config in self.discovery().items():
                writer.write(publish_packet(f"{self.prefix}/{topic}", json.dumps(config), True))
            writer.write(publish_packet(f"{self.base}/status", "online", True))
            writer.write(publish_packet(f"{self.base}/link", self.link, True))
            writer.write(subscribe_packet(f"{self.base}/unlock/set"))
            writer.write(subscribe_packet(f"{self.base}/reboot/set"))
            await writer.drain()
            _LOGGER.info("MQTT: connected, Home Assistant device published")
            ping = asyncio.create_task(self._ping(writer))
            try:
                while True:
                    first, body = await read_packet(reader)
                    if first >> 4 == 3:
                        size = struct.unpack(">H", body[:2])[0]
                        topic = body[2 : 2 + size].decode()
                        start = 2 + size + (2 if first & 6 else 0)
                        await self._command(topic, body[start:].decode(errors="replace").strip())
                    await writer.drain()
            finally:
                ping.cancel()
        finally:
            writer.close()

    async def _ping(self, writer: asyncio.StreamWriter) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE / 2)
            writer.write(b"\xc0\0")
            await writer.drain()

    async def _command(self, topic: str, payload: str) -> None:
        if topic == f"{self.base}/unlock/set" and payload in ("1", "2") and self._unlock:
            answer = await self._unlock(int(payload))
            _LOGGER.info("MQTT: open lock %s -> %s", payload, "ok" if answer.get("ok") else answer.get("error"))
        elif topic == f"{self.base}/reboot/set" and self._reboot:
            answer = await self._reboot()
            _LOGGER.info("MQTT: restart -> %s", "ok" if answer.get("ok") else answer.get("error"))
