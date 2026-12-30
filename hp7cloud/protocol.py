"""Wire format of the EZVIZ device link: LBS handshake and encrypted MQTT (DAS).

Pure functions, no sockets. Adapted from RenierM26/pyEzvizApi (Apache-2.0):
``push/longlink/codec.py`` and ``selfhosted/codec.py`` (pull request 519, by
Luca Zanon). The fixed IV and MD5 steps are what the devices speak.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

IV = b"01234567" + bytes(8)
VERSION = b"\x01\x01\x00"

# LBS commands
AUTH_I, AUTH_II, AUTH_III_KNOWN, AUTH_III_NEW, AUTH_IV_KNOWN, AUTH_IV_NEW = 1, 2, 3, 4, 5, 6
REFRESH_I, REFRESH_II, REFRESH_III, DAS_ASK, DAS_ANSWER = 7, 8, 9, 10, 11
# MQTT packet types
CONNECT, PUBLISH, SUBSCRIBE, PINGREQ, PINGRESP, DISCONNECT = 1, 3, 8, 12, 13, 14

# Refresh statuses that ask a device to authenticate from scratch. A CS-T30 plug
# reacts to 4; the vendor's newer client library names 10 "master key invalid".
UNKNOWN_KEY, INVALID_KEY = 4, 10
REAUTHENTICATE = 0x0B  # CONNACK code that sends a device back to the LBS


# ------------------------------------------------------------------ primitives
def frame(command: int, body: bytes, flags: int = 0) -> bytes:
    out, length = bytearray([command << 4 | flags]), len(body)
    while True:
        length, digit = length >> 7, length & 127
        out.append(digit | (128 if length else 0))
        if not length:
            return bytes(out) + body


def encrypt(key: bytes, plain: bytes) -> bytes:
    pad = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.CBC(IV)).encryptor()
    return enc.update(pad.update(plain) + pad.finalize()) + enc.finalize()


def decrypt(key: bytes, data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("bad ciphertext length")
    dec = Cipher(algorithms.AES(key), modes.CBC(IV)).decryptor()
    pad = padding.PKCS7(128).unpadder()
    return pad.update(dec.update(data) + dec.finalize()) + pad.finalize()


def share_key(serial: str, code: str) -> bytes:
    """Key both sides derive from the serial and the code on the device label."""
    def md5(data: bytes) -> bytes:
        return hashlib.md5(data).hexdigest().upper().encode()
    return md5(md5(md5((code + serial).encode()) + b"www.88075998.com"))


def master_key(randoms: bytes, shared: bytes) -> bytes:
    return hashlib.sha384(randoms + shared).digest()[:8].hex().upper().encode()


def sign(data: bytes, shared: bytes) -> bytes:
    return hmac.digest(shared, hashlib.sha256(data).digest(), "sha256")


def new_session_key() -> bytes:
    return os.urandom(8).hex().upper().encode()


def new_device_id() -> bytes:
    return base64.b64encode(os.urandom(24))


# ------------------------------------------------------------------- handshake
def hello_serial(command: int, body: bytes) -> str:
    """Serial announced by the first frame of a connection."""
    at = 4 if command == AUTH_I and body[1] == 3 else 3
    if command == AUTH_I and body[:3] == b"\x01\x01\x01":  # key exchange, see ecdh.py
        at = 7
    size = body[at]
    if not 0 < size <= 127 or len(body) < at + 1 + size:
        raise ValueError("bad serial")
    return body[at + 1 : at + 1 + size].decode("ascii")


@dataclass
class Handshake:
    """Follows one LBS dialog, whoever answers it, and works out its keys.

    Feed it every frame of both directions. ``session_key`` is set once the
    dialog has produced one. ``master``/``device_id`` start with the saved
    values and are updated by a full authentication.
    """

    serial: str
    shared: bytes
    master: bytes | None = None
    device_id: bytes | None = None
    session_key: bytes | None = None
    randoms: bytes = b""
    code_ok: bool | None = None
    _full: bool = field(default=False, repr=False)

    def feed(self, command: int, body: bytes) -> None:
        name = self.serial.encode()
        if command == AUTH_I:
            tail = body[-33:]
            self._full, self.randoms, self.session_key = True, tail[:1], None
            self.code_ok = hmac.compare_digest(tail[1:], sign(name + tail[:1], self.shared))
        elif command == AUTH_II and body[3] == 0:
            self.randoms += body[4:5]
        elif command in (AUTH_III_KNOWN, AUTH_III_NEW):
            self.randoms += body[3:4]
            if command == AUTH_III_KNOWN:
                self.device_id = body[5:37]
        elif command in (AUTH_IV_KNOWN, AUTH_IV_NEW) and body[3] == 0:
            randoms = self.randoms + body[4:5]
            if len(randoms) != 4 or not hmac.compare_digest(
                body[-32:], sign(name + randoms[2:], self.shared)
            ):
                raise ValueError("bad key signature")
            master, at = master_key(randoms, self.shared), 5
            if command == AUTH_IV_NEW:
                self.device_id = decrypt(master, body[at + 1 : at + 1 + body[at]])
                at += 1 + body[at]
            self.session_key = decrypt(master, body[at + 1 : at + 1 + body[at]])
            self.master = master
        elif command == REFRESH_I:
            self._full, self.session_key = False, None
        elif command == REFRESH_II and body[3] == 0 and self.master:
            self.session_key = decrypt(self.master, body[4:])[2:]


def refresh_request(body: bytes) -> tuple[bytes, bytes]:
    """Return ``(device id, encrypted challenge)`` of a REFRESH_I."""
    at = 4 + body[3]
    if body[at] != 32 or len(body) < at + 49:
        raise ValueError("bad refresh")
    return body[at + 1 : at + 33], body[at + 33 :]


def refresh_reject(status: int) -> bytes:
    return frame(REFRESH_II, VERSION + bytes([status]))


def refresh_accept(master: bytes, challenge: int, mine: int, session: bytes) -> bytes:
    return frame(REFRESH_II, VERSION + b"\0" + encrypt(master, bytes([challenge, mine]) + session))


def auth_ii(serial: str, shared: bytes, r1: int, r2: int) -> bytes:
    return frame(AUTH_II, b"\x01\0\0\0" + bytes([r2]) + sign(serial.encode() + bytes([r1, r2]), shared))


def auth_iv(serial: str, shared: bytes, randoms: bytes, session: bytes, device_id: bytes | None) -> bytes:
    """Answer AUTH_III; ``device_id`` only when the device asked for a new one."""
    master, body = master_key(randoms, shared), b"\x01\0\0\0" + randoms[3:4]
    for secret in (device_id, session) if device_id else (session,):
        blob = encrypt(master, secret)
        body += bytes([len(blob)]) + blob
    body += sign(serial.encode() + randoms[2:], shared)
    return frame(AUTH_IV_NEW if device_id else AUTH_IV_KNOWN, body)


def das_info(body: bytes, session: bytes) -> dict:
    """Decode a DAS_ANSWER."""
    if body[3]:
        raise ValueError(f"DAS lookup refused ({body[3]})")
    return json.loads(decrypt(session, body[4:]))


def das_redirect(body: bytes, session: bytes, address: str, port: int, flags: int = 0) -> bytes:
    """Rewrite only the address and port of a DAS_ANSWER.

    The HP7 panel refuses an answer whose header or layout differs from EZVIZ's.
    """
    plain, old = decrypt(session, body[4:]).decode(), das_info(body, session)["DasInfo"]
    for name, value in (("Address", address), ("Port", port)):
        pattern = rf'("{name}"\s*:\s*){re.escape(json.dumps(old[name]))}'
        plain, found = re.subn(pattern, lambda m: m[1] + json.dumps(value), plain)
        if found != 1:
            raise ValueError(f"no {name} to rewrite")
    return frame(DAS_ANSWER, body[:4] + encrypt(session, plain.encode()), flags)


def das_answer(session: bytes, info: dict) -> bytes:
    return frame(DAS_ANSWER, VERSION + b"\0" + encrypt(session, json.dumps(info, separators=(",", ":")).encode()))


# ------------------------------------------------------------------ MQTT (DAS)
def _text(body: bytes, at: int) -> tuple[bytes, int]:
    size = int.from_bytes(body[at : at + 2], "big")
    end = at + 2 + size
    if end > len(body):
        raise ValueError("truncated string")
    return body[at + 2 : end], end


def connect_info(body: bytes) -> tuple[bytes, str, bytes | None]:
    """Return ``(client id, user name, will payload)`` of a CONNECT."""
    _, at = _text(body, 0)
    flags = body[at + 1]
    client, at = _text(body, at + 4)
    will = None
    if flags & 0x04:
        _, at = _text(body, at)
        will, at = _text(body, at)
    user = _text(body, at)[0] if flags & 0x80 else b""
    return client, user.decode("ascii"), will


def suback(body: bytes) -> bytes:
    """Accept every topic of a SUBSCRIBE."""
    at, granted = 2, b""
    while at < len(body):
        _, at = _text(body, at)
        granted += body[at : at + 1]
        at += 1
    return frame(9, body[:2] + granted)


@dataclass(frozen=True)
class Message:
    topic: str
    packet_id: bytes  # empty for QoS 0
    meta: dict
    body: bytes


def read_publish(first: int, body: bytes, session: bytes) -> Message:
    topic, at = _text(body, 0)
    packet_id = b""
    if first >> 1 & 3:
        packet_id, at = body[at : at + 2], at + 2
    plain = decrypt(session, body[at:])
    size = int.from_bytes(plain[:2], "big")
    meta = json.loads(plain[2 : 2 + size].rstrip(b"\0"))
    if not isinstance(meta, dict):
        raise ValueError("bad metadata")
    return Message(topic.rstrip(b"\0").decode("utf-8", "replace"), packet_id, meta, plain[2 + size :])


def replay(topic: str, session: bytes, meta: dict, body: bytes) -> bytes:
    """A PUBLISH carrying metadata and body exactly as recorded."""
    head, name = json.dumps(meta, separators=(",", ":")).encode(), topic.encode()
    return frame(PUBLISH, struct.pack(">H", len(name)) + name
                 + encrypt(session, struct.pack(">H", len(head)) + head + body))


def publish(topic: str, session: bytes, sequence: int, body: str, version: str = "1.7") -> bytes:
    meta = json.dumps({"CmdVer": version, "Seq": sequence, "isCrypto": 0, "Compress": ""},
                      separators=(",", ":")).encode()
    name = topic.encode()
    return frame(PUBLISH, struct.pack(">H", len(name)) + name
                 + encrypt(session, struct.pack(">H", len(meta)) + meta + body.encode()))
