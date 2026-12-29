"""The newer LBS login, spoken by the HP7 panel: a secp384r1 key exchange.

The layout comes from Rinascimento-Digitale/ezviz-rs2-local (MIT), which worked
it out on an EZVIZ robot vacuum. Public points travel sealed with a key derived
from the device code, so a bridge holding the code can run one exchange with
the doorbell and another with EZVIZ, and translate between the two.
"""
from __future__ import annotations

import hashlib
import hmac

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from . import protocol as p

HELLO = b"\x01\x01\x01"
NONCE = b"012345" + bytes(6)
CURVE = ec.SECP384R1()
POINT, TAG, DEVICE_ID, PROOF = 97, 16, 32, 48


def is_hello(command: int, body: bytes) -> bool:
    return command == p.AUTH_I and body[:3] == HELLO


def point_key(shared: bytes) -> bytes:
    """Key that seals the public points."""
    derived = hashlib.pbkdf2_hmac("sha256", shared, b"www.88075998.com", 3, 32)
    return derived.hex().upper()[10:26].encode()


def seal(key: bytes, plain: bytes, sized: bool = False) -> bytes:
    out = AESGCM(key).encrypt(NONCE, plain, None)
    return out[-TAG:] + (bytes([len(plain)]) if sized else b"") + out[:-TAG]


def unseal(key: bytes, blob: bytes, sized: bool = False) -> bytes:
    data = blob[TAG + 1 :] if sized else blob[TAG:]
    if sized and (len(blob) <= TAG or len(data) != blob[TAG]):
        raise ValueError("bad sealed length")
    try:
        return AESGCM(key).decrypt(NONCE, data + blob[:TAG], None)
    except InvalidTag:
        raise ValueError("sealed with another key") from None


def keypair() -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    private = ec.generate_private_key(CURVE)
    return private, private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def agree(private: ec.EllipticCurvePrivateKey, point: bytes) -> bytes:
    """Master key from our private key and the other side's point."""
    if len(point) != POINT:
        raise ValueError("bad public point")
    secret = private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(CURVE, point))
    return hashlib.md5(secret).hexdigest()[:16].upper().encode()


def proof(serial: str, master: bytes) -> bytes:
    return hmac.digest(master, hashlib.sha384(serial.encode()).digest(), "sha384")


def check_proof(serial: str, master: bytes, given: bytes) -> None:
    if not hmac.compare_digest(given, proof(serial, master)):
        raise ValueError("bad key proof")


def device_answer(serial: str, master: bytes, body: bytes) -> bytes:
    """Read the doorbell's third step; return its device id."""
    if len(body) != 4 + DEVICE_ID + PROOF or body[3] != DEVICE_ID:
        raise ValueError("unknown key confirmation")
    check_proof(serial, master, body[4 + DEVICE_ID :])
    return body[4 : 4 + DEVICE_ID]


def cloud_answer(serial: str, master: bytes, body: bytes) -> tuple[bytes, bytes]:
    """Read the last step of the login; return device id and session key."""
    middle = 4 + TAG + 1 + DEVICE_ID
    if len(body) < middle + TAG + 1 + PROOF or body[3]:
        raise ValueError("login refused or unknown")
    check_proof(serial, master, body[-PROOF:])
    return (unseal(master, body[4:middle], sized=True),
            unseal(master, body[middle:-PROOF], sized=True))


def build_answer(serial: str, master: bytes, head: bytes, device_id: bytes, session: bytes) -> bytes:
    return head + seal(master, device_id, sized=True) + seal(master, session, sized=True) + proof(serial, master)


class Translator:
    """Sit inside one LBS dialog, holding one master key towards each side.

    ``translate`` returns the body to pass on. ``session_key`` is set once the
    dialog has produced one; it is the same on both sides.
    """

    def __init__(self, serial: str, shared: bytes, master: bytes | None,
                 cloud_master: bytes | None, device_id: bytes | None) -> None:
        self.serial, self.key = serial, point_key(shared)
        self.master, self.cloud_master, self.device_id = master, cloud_master, device_id
        self.session_key: bytes | None = None

    def translate(self, command: int, body: bytes) -> bytes:
        if command == p.AUTH_I:
            at = 8 + body[7]
            self._doorbell_point = unseal(self.key, body[at:])
            self._private, ours = keypair()
            return body[:at] + seal(self.key, ours)
        if command == p.AUTH_II:
            head, sealed = body[:-(TAG + POINT)], body[-(TAG + POINT):]
            self.cloud_master = agree(self._private, unseal(self.key, sealed))
            private, ours = keypair()
            self.master = agree(private, self._doorbell_point)
            return head + seal(self.key, ours)
        if command == p.AUTH_III_NEW:  # key confirmation, with the id it holds
            self.device_id = device_answer(self.serial, self.master, body)
            return body[: -PROOF] + proof(self.serial, self.cloud_master)
        if command == p.AUTH_IV_NEW:
            self.device_id, self.session_key = cloud_answer(self.serial, self.cloud_master, body)
            return build_answer(self.serial, self.master, body[:4], self.device_id, self.session_key)
        # Renewals look like the old ones, but each side has its own master key.
        if command == p.REFRESH_I:
            _, secret = p.refresh_request(body)
            return body[: -len(secret)] + p.encrypt(self.cloud_master, p.decrypt(self.master, secret))
        if command == p.REFRESH_II:
            if body[3]:
                return body
            plain = p.decrypt(self.cloud_master, body[4:])
            self.session_key = plain[2:]
            return body[:4] + p.encrypt(self.master, plain)
        if command == p.REFRESH_III:
            return body[:3] + p.encrypt(self.cloud_master, p.decrypt(self.master, body[3:]))
        return body
