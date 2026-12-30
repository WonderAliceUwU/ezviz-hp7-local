"""The server between a simulated doorbell and a simulated EZVIZ cloud."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import socket
import stat
import struct

import pytest

from hp7cloud import ecdh
from hp7cloud import protocol as p
from hp7cloud.server import Config, Server, read_frame

SERIAL, CODE = "BC0000001", "ABCDEF"


_NEXT_PORT = [random.randrange(20000, 30000)]


def port() -> int:
    """A free port below the range the OS gives outgoing connections, so they never collide."""
    while True:
        _NEXT_PORT[0] += 1
        with socket.socket() as sock:
            try:
                sock.bind(("0.0.0.0", _NEXT_PORT[0]))
            except OSError:
                continue
            return _NEXT_PORT[0]


def text(value: bytes) -> bytes:
    return struct.pack(">H", len(value)) + value


class Doorbell:
    """Talks like the HP7 panel: renewal first when it has keys, then full login."""

    def __init__(self, server: Server, code: str = CODE, mode: bytes | None = None,
                 exchange: bool = False) -> None:
        self.exchange = exchange  # the newer login of the HP7 panel
        self.hello = p.VERSION if mode is None else b"\x01\x03\0" + mode
        self.lbs, self.shared = server.config.lbs_port, p.share_key(SERIAL, code)
        self.master = self.device_id = self.session = None
        self.das, self.steps = None, []

    async def login(self) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.lbs)

        async def ask(command: int, body: bytes) -> tuple[int, bytes]:
            writer.write(p.frame(command, body))
            first, answer, _ = await asyncio.wait_for(read_frame(reader), 3)
            return first >> 4, answer

        name = SERIAL.encode()
        try:
            if self.master:
                self.steps.append("renew")
                command, body = await ask(p.REFRESH_I, p.VERSION + bytes([len(name)]) + name + b"\x20"
                                          + self.device_id + p.encrypt(self.master, b"\x07"))
                if body[3]:
                    self.steps.append("rejected")
                    self.master = None
                    return await self.login()
                plain = p.decrypt(self.master, body[4:])
                assert (command, plain[0]) == (p.REFRESH_II, 7)
                self.session = plain[2:]
                writer.write(p.frame(p.REFRESH_III, p.VERSION + p.encrypt(self.master, plain[1:2])))
            elif self.exchange:
                self.steps.append("exchange")
                key = ecdh.point_key(self.shared)
                private, point = ecdh.keypair()
                writer.write(p.frame(p.AUTH_I, ecdh.HELLO + b"\x01\x02\0\0" + bytes([len(name)]) + name
                                     + ecdh.seal(key, point), 10))
                first, body, _ = await asyncio.wait_for(read_frame(reader), 3)
                assert (first, body[:5]) == (p.AUTH_II << 4 | 10, b"\x01\x01\0\0\0")
                self.master = ecdh.agree(private, ecdh.unseal(key, body[5:]))
                if not self.device_id:
                    self.device_id = p.new_device_id()
                command, body = await ask(p.AUTH_III_NEW, p.VERSION + bytes([32]) + self.device_id
                                          + ecdh.proof(SERIAL, self.master))
                assert command == p.AUTH_IV_NEW
                device_id, self.session = ecdh.cloud_answer(SERIAL, self.master, body)
                assert device_id == self.device_id
            else:
                self.steps.append("login")
                r1, r3 = b"\x11", b"\x33"
                _, body = await ask(p.AUTH_I, self.hello + bytes([len(name)]) + name + r1
                                    + p.sign(name + r1, self.shared))
                r2 = body[4:5]
                assert body[5:] == p.sign(name + r1 + r2, self.shared)
                known = self.device_id is not None
                command, body = await ask(
                    p.AUTH_III_KNOWN if known else p.AUTH_III_NEW,
                    p.VERSION + r3 + (b"\x20" + self.device_id if known else b"") + p.sign(name + r2 + r3, self.shared))
                assert command == (p.AUTH_IV_KNOWN if known else p.AUTH_IV_NEW)
                self.master, at = p.master_key(r1 + r2 + r3 + body[4:5], self.shared), 5
                if not known:
                    self.device_id, at = p.decrypt(self.master, body[6:54]), 54
                self.session = p.decrypt(self.master, body[at + 1 : at + 33])
            command, body = await ask(p.DAS_ASK, p.VERSION + p.encrypt(
                self.session, json.dumps({"DevSerial": SERIAL, "Type": "DAS", "Mode": 4}).encode()))
            assert command == p.DAS_ANSWER
            self.das = p.das_info(body, self.session)["DasInfo"]
        finally:
            writer.close()

    async def connect(self, will_key: bytes | None = None) -> int:
        self.reader, self.writer = await asyncio.open_connection(self.das["Address"], self.das["Port"])
        will = p.encrypt(will_key or self.session, b'{"model":"HP7"}\0')
        self.writer.write(p.frame(p.CONNECT, text(b"MQTT") + b"\x04\x84\0\x1e" + text(b"" if self.exchange else self.device_id)
                                  + text(b"/will") + text(will) + text(SERIAL.encode())))
        first, body, _ = await asyncio.wait_for(read_frame(self.reader), 3)
        assert first == 0x20
        return body[1]

    async def subscribe(self) -> p.Message:
        self.writer.write(p.frame(p.SUBSCRIBE, b"\0\x01" + text(f"/{SERIAL}/#".encode()) + b"\x01", 2))
        first, body, _ = await asyncio.wait_for(read_frame(self.reader), 3)
        assert (first, body) == (0x90, b"\0\x01\x01")
        return await self.receive()

    async def receive(self) -> p.Message:
        first, body, _ = await asyncio.wait_for(read_frame(self.reader), 3)
        assert first >> 4 == p.PUBLISH
        return p.read_publish(first, body, self.session)

    async def send(self, topic: str, body: bytes, packet: bytes = b"\0\x09") -> None:
        """Publish with QoS 1 and check that it is acknowledged."""
        meta = b'{"CmdVer":"1.0","Seq":5}'
        self.writer.write(p.frame(p.PUBLISH, text(topic.encode()) + packet
                                  + p.encrypt(self.session, struct.pack(">H", len(meta)) + meta + body), 2))
        first, answer, _ = await asyncio.wait_for(read_frame(self.reader), 3)
        assert (first >> 4, answer) == (4, packet)


@pytest.fixture
async def make(tmp_path):
    servers = []

    async def _make(mode: str, name: str, upstream: int | None = None, code: str = CODE, seen=None) -> Server:
        server = Server(Config(SERIAL, code, "127.0.0.1", mode, tmp_path / name, "127.0.0.1", upstream or port(),
                               lbs_port=port(), das_port=port(), control_port=port()), None if seen is None else lambda who, msg: seen.append((who, msg)))
        await server.start()
        servers.append(server)
        return server

    yield _make
    for server in servers:
        await server.stop()


async def test_local_login_then_messages(make):
    seen = []
    server = await make("local", "home", seen=seen)
    bell = Doorbell(server)
    await bell.login()
    assert await bell.connect() == 0
    assert json.loads((await bell.subscribe()).body) == {"KeepAlive": {"Interval": 30}}
    await bell.send("/1100/12355", b"<Request/>")
    await bell.send("/1100/12319", b"<Request/>", b"\0\x0a")
    answer = await bell.receive()
    assert answer.topic == f"/{SERIAL}/1100/12320" and b"<TimeStamp>" in answer.body
    assert [message.topic for _, message in seen] == ["/1100/12355", "/1100/12319"]
    bell.writer.write(b"\xc0\0")
    assert (await asyncio.wait_for(read_frame(bell.reader), 3))[0] == 0xD0


async def test_keys_survive_a_restart_in_private_files(make):
    first = await make("local", "home")
    bell = Doorbell(first)
    await bell.login()
    await first.stop()
    bell.lbs = (await make("local", "home")).config.lbs_port
    await bell.login()
    assert bell.steps == ["login", "renew"]
    assert stat.S_IMODE(os.stat(first.store.keys).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(first.config.data).st_mode) == 0o700


async def test_bridge_learns_everything_and_changes_only_the_address(make):
    seen = []
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port, seen=seen)
    bell = Doorbell(cloud)
    await bell.login()  # already registered with EZVIZ before we existed
    identity = bell.device_id
    bell.lbs = bridge.config.lbs_port
    await bell.login()
    assert bell.steps == ["login", "renew", "rejected", "login"]
    assert bell.das["Port"] == bridge.config.das_port and bell.das["ServerID"] == "hp7_local"
    assert await bell.connect() == 0
    assert bridge.connected == "bridge" and cloud.connected == "local"
    await bell.subscribe()
    await bell.send("/1100/12355", b"\xff\x00binary")
    assert ("device", "/1100/12355") in [(who, m.topic) for who, m in seen]
    assert ("cloud", f"/{SERIAL}/1000/1") in [(who, m.topic) for who, m in seen]
    # Same identity and keys on the three sides, so it can go back to EZVIZ.
    assert identity == bell.device_id == bridge.device_id == cloud.device_id
    assert bell.master == bridge.master == cloud.master
    assert stat.S_IMODE(os.stat(bridge.store.log).st_mode) == 0o600
    bell.writer.close()
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"]


async def test_auto_covers_an_outage_without_changing_the_doorbells_keys(make):
    cloud = await make("local", "cloud")
    home = await make("auto", "home", cloud.config.lbs_port)
    bell = Doorbell(home)
    await bell.login()
    assert await bell.connect() == 0 and home.connected == "bridge"
    before = bell.master, bell.device_id
    await cloud.stop()
    assert await asyncio.wait_for(bell.reader.read(), 3) == b""  # link dropped with EZVIZ
    await bell.login()
    assert await bell.connect() == 0 and home.connected == "local"
    assert (bell.master, bell.device_id) == before and bell.steps == ["login", "renew"]


async def test_auto_returns_to_ezviz(make, monkeypatch):
    monkeypatch.setattr("hp7cloud.server.PROBE_EVERY", 0.05)
    cloud = await make("local", "cloud")
    lbs = cloud.config.lbs_port
    await cloud.stop()
    home = await make("auto", "home", lbs)
    bell = Doorbell(home)
    await bell.login()
    assert await bell.connect() == 0 and home.connected == "local"
    await cloud.start()
    assert await asyncio.wait_for(bell.reader.read(), 3) == b""


async def test_bridge_never_answers_for_ezviz(make):
    bell = Doorbell(await make("bridge", "home"))  # nobody upstream
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        await bell.login()


async def test_bridge_steps_aside_if_the_doorbell_will_not_log_in(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(cloud)
    await bell.login()
    keys = bell.master
    bell.lbs = bridge.config.lbs_port
    await bell.login()
    bridge.master = None  # as if it had ignored us and kept its old keys
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"] and bell.master != keys
    assert bell.das["Port"] == cloud.config.das_port  # straight to EZVIZ
    assert await bell.connect() == 0


@pytest.mark.parametrize("mode", [None, b"\x02", b"\x02\0"])  # the last one is a layout we do not know
async def test_bridge_reads_every_login_layout(make, mode):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    cloud._is_ours = lambda *_: True
    bell = Doorbell(bridge, mode=mode)
    await bell.login()
    assert bridge.master == bell.master and await bell.connect() == 0
    assert not (bridge.config.data / "unread.json").exists()


async def test_unreadable_login_is_kept_privately(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bridge._is_ours = lambda *_: False
    bell = Doorbell(bridge)
    await bell.login()
    assert bell.das["Port"] == cloud.config.das_port
    await asyncio.sleep(0.05)
    kept = bridge.config.data / "unread.json"
    assert len(json.loads(kept.read_text())) == 6 and kept.stat().st_mode & 0o777 == 0o600


async def test_bridge_translates_the_key_exchange(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    assert bridge.master == bell.master != bridge.cloud_master == cloud.master
    assert bell.das["Port"] == bridge.config.das_port and await bell.connect() == 0
    assert not (bridge.config.data / "unread.json").exists()
    bell.steps.clear()
    await bell.login()  # a renewal, translated between the two keys
    assert bell.steps == ["renew"] and await bell.connect() == 0


async def test_exchange_survives_an_outage_and_comes_back(make):
    cloud = await make("local", "cloud")
    bridge = await make("auto", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    upstream, bridge.config.upstream_port = bridge.config.upstream_port, port()
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"] and await bell.connect() == 0
    bridge.config.upstream_port = upstream
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"] and await bell.connect() == 0


async def test_failed_translation_leaves_the_doorbell_working(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    original = ecdh.Translator.translate

    def broken(self, command, body):
        if command == p.AUTH_III_NEW:
            raise ValueError("boom")
        return original(self, command, body)

    ecdh.Translator.translate = broken
    try:
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
            await Doorbell(bridge, exchange=True).login()
    finally:
        ecdh.Translator.translate = original
    bell = Doorbell(bridge, exchange=True)
    await bell.login()  # relayed untouched, straight to the cloud
    assert bell.das["Port"] == cloud.config.das_port and bell.master == cloud.master


async def test_wrong_code_does_not_touch_the_exchange(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port, code="ZZZZZZ")
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    assert bell.das["Port"] == cloud.config.das_port and bridge.master is None


async def test_wrong_code_in_the_bridge_leaves_the_doorbell_working(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port, code="WRONGX")
    bell = Doorbell(bridge)
    await bell.login()
    assert bell.das["Port"] == cloud.config.das_port  # untouched: goes straight to EZVIZ
    assert await bell.connect() == 0 and cloud.connected == "local"
    assert bridge.master is None and not bridge.store.keys.exists()


async def test_local_refuses_strangers(make):
    server = await make("local", "home")
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        await Doorbell(server, "WRONGX").login()
    bell = Doorbell(server)
    await bell.login()
    assert await bell.connect(will_key=p.new_session_key()) == p.REAUTHENTICATE
    assert await bell.connect() == 0
    assert await bell.connect() == p.REAUTHENTICATE  # a key is good for one connection


async def test_garbage_does_not_stop_the_server(make):
    server = await make("local", "home")
    for junk in (b"\x10\x00", b"\x70\x03\x01\x01\x00", b"\xff" * 40, b"GET / HTTP/1.1\r\n\r\n"):
        for target in (server.config.lbs_port, server.config.das_port):
            _, writer = await asyncio.open_connection("127.0.0.1", target)
            writer.write(junk)
            writer.close()
    await Doorbell(server).login()


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        Config(SERIAL, CODE, "127.0.0.1", "cloud")


def test_redirect_changes_only_the_address():
    session = p.new_session_key()
    text = b'{"Type": "DAS","DasInfo":{"Port":8820, "Address":"10.0.0.1","UdpPort":8820}}'
    body = b"\x01\0\0\0" + p.encrypt(session, text)
    out = p.das_redirect(body, session, "192.168.1.2", 9999, 2)
    assert out[0] == p.DAS_ANSWER << 4 | 2 and out[2:6] == body[:4]
    assert p.decrypt(session, out[6:]) == text.replace(b"10.0.0.1", b"192.168.1.2").replace(b'"Port":8820', b'"Port":9999')


async def test_bridge_stops_a_login_loop(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    for _ in range(9):
        await bell.login()
    assert bell.das["Port"] == cloud.config.das_port  # straight to EZVIZ again


async def test_local_mode_with_the_key_exchange(make):
    server = await make("local", "home")
    bell = Doorbell(server, exchange=True)
    await bell.login()
    assert await bell.connect() == 0 and server.cloud_master
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"] and await bell.connect() == 0


async def test_welcome_is_learned_by_the_bridge_and_replayed_locally(make):
    cloud = await make("local", "cloud")
    code = b"<Request><OperationCode>abc</OperationCode></Request>\x00"
    cloud.store.welcome.write_text(json.dumps(
        {"1000/13433": {"topic": f"/{SERIAL}/1000/13433", "meta": {"CmdVer": "1.7", "Seq": 0, "isCrypto": 0, "IsCompressed": 0}, "body": code.hex()}}))
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    first = await bell.subscribe()
    assert first.topic == f"/{SERIAL}/1000/13433" and first.body == code
    await asyncio.sleep(0.05)
    learned = bridge.store.load_welcome()
    assert learned.pop("das") and learned == cloud.store.load_welcome()
    home = await make("local", "home")  # same folder, no cloud at all
    bell.lbs = home.config.lbs_port
    bell.steps.clear()
    await bell.login()
    assert bell.steps == ["renew"] and await bell.connect() == 0
    replayed = await bell.subscribe()
    assert (replayed.body, replayed.meta) == (code, first.meta)


async def test_replies_are_learned_and_given_locally(make):
    cloud = await make("local", "cloud")
    topic = f"/{SERIAL}/1100/14340"
    answer = b'{"authkey":"k","result":0}'
    cloud.store.welcome.write_text(json.dumps({"reply:1100/14340": {
        "topic": f"/{SERIAL}/1100/14341", "meta": {"CmdVer": "2.0", "Seq": 2}, "body": answer.hex()}}))
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    await bell.send(topic, b"<Request/>")
    got = await bell.receive()
    assert got.body == answer and got.meta["Seq"] == 5
    await asyncio.sleep(0.05)
    assert bridge.store.load_welcome()["reply:1100/14340"]["body"] == answer.hex()
    home = await make("local", "home")
    bell.lbs = home.config.lbs_port
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    await bell.send(topic, b"<Request/>")
    again = await bell.receive()
    assert (again.topic, again.body) == (got.topic, answer)


async def test_unnumbered_and_tunnelled_replies(make):
    cloud = await make("local", "cloud")
    ok = b'{"result":0}'
    tunnel = b'P{"childdevid":"X","cmd":10340,"contextlen":5,"domain":1100,"result":0}<R/>'
    cloud.store.welcome.write_text(json.dumps({
        "reply:/7002/1": {"topic": f"/{SERIAL}/7002/2", "meta": {"CmdVer": "2.0", "Seq": 0}, "body": ok.hex()},
        "reply:/7002/7:1100/10339": {"topic": f"/{SERIAL}/7002/8", "meta": {"CmdVer": "2.0", "Seq": 3},
                                     "body": tunnel.hex()}}))
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    await bell.send("/7002/1", b'[{"connected":true}]')
    assert (await bell.receive()).body == ok
    await bell.send("/7002/7", b'P{"childdevid":"X","cmd":10339,"contextlen":1,"domain":1100}<Q/>')
    assert (await bell.receive()).body == tunnel
    await bell.send("/7002/7", b'P{"childdevid":"X","cmd":12382,"contextlen":1,"domain":3100}<Q/>')
    await asyncio.sleep(0.05)
    learned = bridge.store.load_welcome()
    assert learned["reply:/7002/1"]["body"] == ok.hex() and "reply:/7002/7" not in learned
    assert learned["reply:/7002/7:1100/10339"]["body"] == tunnel.hex()


async def test_local_answers_with_ezviz_das_details(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    seen = bridge.store.load_welcome()["das"]["DasInfo"]
    home = await make("local", "home")
    bell.lbs = home.config.lbs_port
    await bell.login()
    assert bell.das == seen | {"Address": "127.0.0.1", "Port": home.config.das_port}
    assert await bell.connect() == 0


async def test_local_reuses_ezviz_session_key(make):
    cloud = await make("local", "cloud")
    bridge = await make("bridge", "home", cloud.config.lbs_port)
    bell = Doorbell(bridge, exchange=True)
    await bell.login()
    first = bell.session
    await bell.login()  # a renewal through the bridge
    assert bridge.store.load_session() == bell.session
    home = await make("local", "home")
    bell.lbs = home.config.lbs_port
    expected = bell.session
    await bell.login()
    assert bell.session == expected and first
    assert await bell.connect() == 0


async def control(server: Server, ask: dict) -> dict:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.config.control_port)
    writer.write(json.dumps(ask).encode() + b"\n")
    answer = json.loads(await asyncio.wait_for(reader.readline(), 3))
    writer.close()
    return answer


async def test_control_port_sends_to_the_doorbell(make):
    home = await make("local", "home")
    assert await control(home, {"op": "send", "topic": "7002/20102", "body": "00"}) == {"ok": False}
    bell = Doorbell(home, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    assert (await control(home, {"op": "state"}))["connected"] == "local"
    body = b"<Request><Type>Talk</Type></Request>"
    meta = {"CmdVer": "2.0", "Seq": 7}
    assert (await control(home, {"op": "send", "topic": "7002/20102", "meta": meta, "body": body.hex()}))["ok"]
    while (message := await bell.receive()).topic != f"/{SERIAL}/7002/20102":
        pass
    assert (message.body, message.meta) == (body, meta)
    assert not (await control(home, {"op": "nope"}))["ok"]
    full = f"/iot/{SERIAL}/global/0-global/model/service/operate/X"
    assert (await control(home, {"op": "send", "topic": full, "body": "7b7d"}))["ok"]
    while (message := await bell.receive()).topic != full:
        pass


async def test_media_capture_keeps_what_arrives(tmp_path):
    from hp7cloud.media import Capture
    capture = Capture(tmp_path, port())
    await capture.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", capture.port)
    writer.write(b"hello station")
    await writer.drain()
    writer.close()
    for _ in range(50):
        files = list((tmp_path / "media").glob("*.bin"))
        if files:
            break
        await asyncio.sleep(0.02)
    assert files[0].read_bytes() == b"hello station"
    await capture.stop()


def test_adts_frames_are_split_and_wrapped():
    from hp7cloud.media import adts_frames, audio_packet
    def frame(n):
        size = 7 + n
        return bytes([0xFF, 0xF1, 0x60, 0x40 | size >> 11, size >> 3 & 0xFF, (size & 7) << 5 | 0x1F, 0xFC]) + b"x" * n
    data = frame(3) + frame(10)
    assert list(adts_frames(data)) == [frame(3), frame(10)]
    assert audio_packet(frame(3)) == b"$\x02\x00\x0e\x41\0\0\0" + frame(3)


async def test_lbs_pings_are_answered_at_home(make):
    home = await make("local", "home")
    reader, writer = await asyncio.open_connection("127.0.0.1", home.config.lbs_port)
    for _ in range(2):
        writer.write(p.frame(p.PINGREQ, b""))
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(2), 3) == bytes([p.PINGRESP << 4, 0])
    writer.close()


async def test_reboot_through_the_control_port(make):
    home = await make("local", "home")
    assert not (await control(home, {"op": "reboot"}))["ok"]  # not connected
    bell = Doorbell(home, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    assert (await control(home, {"op": "reboot"}))["ok"]
    while (message := await bell.receive()).topic != f"/{SERIAL}/1100/10369":
        pass
    assert b"<SysOp>REBOOT</SysOp>" in message.body and message.meta["CmdVer"] == "2.0"


UNLOCK_TOPIC = f"/iot/{SERIAL}/BC0000001/1-Video/model/service/operate/DoorLockMgr/RemoteUnlockReq"


async def test_unlock_through_the_control_port(make):
    home = await make("local", "home")
    order = {"data": {"unLockInfo": {"bindCode": "b", "lockNo": 2, "streamToken": "", "userName": "Hassio"}}}
    assert not (await control(home, {"op": "unlock"}))["ok"]  # nothing learned yet
    home.store.keep_value("unlock", {"topic": UNLOCK_TOPIC, "meta": {"CmdVer": "1.0", "Seq": 1},
                                     "body": json.dumps(order).encode().hex()})
    bell = Doorbell(home, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    asked = asyncio.create_task(control(home, {"op": "unlock", "lock": 1, "user": "Casa"}))
    while (message := await bell.receive()).topic != UNLOCK_TOPIC:
        pass
    assert json.loads(message.body)["data"]["unLockInfo"] | {"bindCode": "b"} == {
        "bindCode": "b", "lockNo": 1, "streamToken": "", "userName": "Casa"}
    await bell.send(UNLOCK_TOPIC.replace("/operate/", "/operate_reply/"),
                    b'{"status":200,"code":"0x00000000","errorMsg":"success!","data":{}}')
    answer = await asyncio.wait_for(asked, 5)
    assert answer["ok"] and answer["answer"]["status"] == 200


async def test_unlock_order_is_learned_from_records(make, tmp_path):
    home = await make("local", "home")
    order = '{"data":{"unLockInfo":{"bindCode":"b","lockNo":2}}}'
    home.store.log.write_text(json.dumps({"from": "cloud", "topic": UNLOCK_TOPIC, "meta": {"Seq": 3},
                                          "text": order}) + "\n")
    again = Server(home.config)
    assert bytes.fromhex(again.store.load_welcome()["unlock"]["body"]).decode() == order


async def test_events_reach_listeners(make):
    home = await make("local", "home")
    reader, writer = await asyncio.open_connection("127.0.0.1", home.config.control_port)
    writer.write(b'{"op": "events"}\n')
    assert json.loads(await asyncio.wait_for(reader.readline(), 3))["ok"]
    bell = Doorbell(home, exchange=True)
    await bell.login()
    assert await bell.connect() == 0
    await bell.subscribe()
    head = b'{ "childdevid": "BC0000001", "cmd": 4673, "domain": 2000, "contextlen": 40 }\n'
    await bell.send(f"/{SERIAL}/7002/7", b"\0\0\0" + bytes([len(head)]) + head
                    + b'{"status":1,"callType":0,"timestamp":"t"}')
    event = json.loads(await asyncio.wait_for(reader.readline(), 3))
    assert event == {"event": "call", "status": 1, "type": 0, "time": "t"}
    writer.close()


async def test_home_assistant_over_mqtt():
    from hp7cloud.home import Home, publish_packet, read_packet
    got, opened, clients = [], [], []

    async def broker(reader, writer):
        clients.append(writer)
        first, body = await read_packet(reader)
        assert first == 0x10 and b"hp7cloud/S1/status" in body
        writer.write(b"\x20\x02\0\0")
        while True:
            try:
                first, body = await read_packet(reader)
            except asyncio.IncompleteReadError:
                return
            if first >> 4 == 3:
                size = int.from_bytes(body[:2], "big")
                got.append((body[2:2 + size].decode(), body[2 + size:].decode(), bool(first & 1)))
            elif first >> 4 == 8:
                writer.write(b"\x90\x03\0\x01\0")
                if b"unlock/set" in body:
                    writer.write(publish_packet("hp7cloud/S1/unlock/set", "1"))
                if b"reboot/set" in body:
                    writer.write(publish_packet("hp7cloud/S1/reboot/set", "PRESS"))

    async def unlock(lock):
        opened.append(lock)
        return {"ok": True}

    async def reboot():
        opened.append("reboot")
        return {"ok": True}

    server = await asyncio.start_server(broker, "127.0.0.1", 0)
    home = Home("S1", "127.0.0.1", server.sockets[0].getsockname()[1], unlock=unlock, reboot=reboot)
    await home.start()
    for _ in range(100):
        if len(opened) == 2:
            break
        await asyncio.sleep(0.02)
    assert opened == [1, "reboot"]
    topics = {topic for topic, _, retain in got if retain}
    restart = json.loads(next(c for t, c, _ in got if t == "homeassistant/button/hp7cloud_S1/reboot/config"))
    assert restart["entity_category"] == "config"  # on the device page, not on dashboards
    assert "homeassistant/button/hp7cloud_S1/door/config" in topics and ("hp7cloud/S1/status", "online", True) in got
    home.set_link("local")
    home.event({"event": "alarm", "type": "intelligentDetection"})
    home.event({"event": "alarm", "type": "opengatemsg"})
    home.event({"event": "call", "status": 2})  # our own talk session: not a ring
    home.event({"event": "call", "status": 1})
    await asyncio.sleep(0.1)
    assert ("hp7cloud/S1/link", "local", True) in got
    assert [t for t, _, _ in got if t.endswith(("/motion", "/ring"))] == ["hp7cloud/S1/motion", "hp7cloud/S1/ring"]
    assert json.loads([p for t, p, _ in got if t.endswith("/event")][-1]) == {"event_type": "call", "status": 1}
    await home.stop()
    server.close()


TALK_XML = ('<?xml version="1.0" encoding="utf-8"?>\n<Request>\n\t<OperationCode>ABC</OperationCode>\n'
            '\t<MediaServerInfo Address="relay.example" Port="6000" Domain="relay.example" PortEx="6001" '
            'SessionID="3306:00112233445566778899aabbccddeeff" />\n\t<TransEncryption Type="1" PublicKey="k" />\n'
            '\t<Timestamp>1</Timestamp>\n</Request>\n')


def tunnelled(command: int, xml: str, result: bool = False) -> bytes:
    head = {"result": 0} if result else {}
    head = json.dumps(head | {"childdevid": "BC0000002", "cmd": command, "domain": 3300,
                              "contextlen": len(xml)}, indent="\t" if result else None).encode()
    head = head.replace(b": ", b":\t") + b"\n"  # the station writes a tab after each colon
    return len(head).to_bytes(4, "big") + head + xml.encode()


async def test_talk_stays_at_home(tmp_path):
    from hp7cloud.media import audio_packet
    home = Server(Config(SERIAL, CODE, "127.0.0.1", "local", tmp_path / "home", "127.0.0.1", port(),
                         lbs_port=port(), das_port=port(), control_port=port(), media_port=port()))
    await home.start()
    try:
        assert not (await control(home, {"op": "talk"}))["ok"]  # nothing learned yet
        home.store.keep_value("talk", {"topic": f"/{SERIAL}/7002/20102", "meta": {"CmdVer": "V2.0.0", "Seq": 1},
                                       "body": tunnelled(13057, TALK_XML).hex()})
        bell = Doorbell(home, exchange=True)
        await bell.login()
        assert await bell.connect() == 0
        await bell.subscribe()
        reader, writer = await asyncio.open_connection("127.0.0.1", home.config.control_port)
        writer.write(b'{"op": "talk"}\n')
        while (message := await bell.receive()).topic != f"/{SERIAL}/7002/20102":
            pass
        order = message.body.decode()
        assert '"cmd":13057' in order and "TransEncryption" not in order and "relay.example" not in order
        server = re.search(r'Address="([^"]*)" Port="(\d+)".*SessionID="([^"]*)"', order)
        assert (server[1], int(server[2])) == ("127.0.0.1", home.config.media_port)
        assert server[3].startswith("3306:") and server[3] != "3306:00112233445566778899aabbccddeeff"
        await bell.send(f"/{SERIAL}/7002/20103", tunnelled(13058, "<Response><Result>0</Result>"
                                                            "<Session>3009</Session></Response>", True))
        station_reader, station_writer = await asyncio.open_connection("127.0.0.1", home.config.media_port)
        hello = b"\0\0\x0b\xba\0\x07" + server[3].encode()
        station_writer.write(b"$\x01" + len(hello).to_bytes(2, "big") + hello + audio_packet(b"street"))
        assert json.loads(await asyncio.wait_for(reader.readline(), 3)) == {"ok": True, "session": 3009}
        assert await asyncio.wait_for(reader.readexactly(8), 3) == b"\0\x06street"
        writer.write(b"\0\x05hello")
        assert await asyncio.wait_for(station_reader.readexactly(13), 3) == audio_packet(b"hello")
        writer.close()
        while (message := await bell.receive()).topic != f"/{SERIAL}/7002/20102":
            pass
        assert '"cmd":13059' in message.body.decode() and "<Session>3009</Session>" in message.body.decode()
        assert await asyncio.wait_for(station_reader.read(), 3) == b""  # the media link is closed
        assert home._capture.handler is None and home._talk_reply is None  # ready for the next call
    finally:
        await home.stop()


def test_welcome_keeps_the_panel_at_home():
    from hp7cloud.server import at_home
    general = json.dumps({"DCLOG": {"Addr": "log.example", "Enable": 1, "Port": 443},
                          "IcmpIp": {"addrList": [{"addr": "203.0.113.1"}], "enable": 1},
                          "NTP": {"Addr": "pool.example"}}).encode() + b"\0"
    changed = at_home("1100/1", general, "192.168.1.2")
    data = json.loads(changed.rstrip(b"\0"))
    assert changed.endswith(b"\0") and data["DCLOG"]["Enable"] == 0
    assert data["IcmpIp"]["addrList"] == [{"addr": "192.168.1.2"}] and data["NTP"] == {"Addr": "pool.example"}
    alarms = b'{"AlarmCenter":{"Addr":"alarm.example","Interval":60,"Port":7400}}'
    assert at_home("2000/1", alarms, "192.168.1.2") == alarms  # no alarm port: left alone
    assert json.loads(at_home("2000/1", alarms, "192.168.1.2", 7400))["AlarmCenter"] == {
        "Addr": "192.168.1.2", "Interval": 60, "Port": 7400}
    assert at_home("3000/1", b"<xml/>", "192.168.1.2") == b"<xml/>"


def test_saved_answers_point_home():
    from hp7cloud.server import at_home
    relays = json.dumps({"Result": 0, "ServerInfo": [{"Addr": "203.0.113.1", "Port": 6400}]}).encode()
    assert json.loads(at_home("reply:1100/10381", relays, "192.168.1.10"))["ServerInfo"][0]["Addr"] == "192.168.1.10"
    token = json.dumps({"status": 200, "data": {"token": "t", "host": "api.example"}}).encode()
    name = "reply:/iot/BC0000000/global/0-global/model/service/query/DeviceAuth/QueryToken"
    assert json.loads(at_home(name, token, "192.168.1.10"))["data"] == {"token": "t", "host": "192.168.1.10"}
    assert at_home("reply:1100/99", relays, "192.168.1.10") == relays


async def test_local_welcome_points_the_alarm_center_home(tmp_path):
    home = Server(Config(SERIAL, CODE, "127.0.0.1", "local", tmp_path / "home", "127.0.0.1", port(),
                         lbs_port=port(), das_port=port(), control_port=0, alarm_port=port()))
    await home.start()
    try:
        home.store.keep_value("2000/1", {"topic": f"/{SERIAL}/2000/1", "meta": {"CmdVer": "1.0"},
                                         "body": b'{"AlarmCenter":{"Addr":"alarm.example","Port":7400}}'.hex()})
        bell = Doorbell(home, exchange=True)
        await bell.login()
        assert await bell.connect() == 0
        message = await bell.subscribe()
        while message.topic != f"/{SERIAL}/2000/1":
            message = await bell.receive()
        center = json.loads(message.body)["AlarmCenter"]
        assert center == {"Addr": "127.0.0.1", "Port": home.config.alarm_port}
        _, writer = await asyncio.open_connection("127.0.0.1", center["Port"])
        writer.write(b"alarm!")
        await writer.drain()
        writer.close()
        for _ in range(50):
            files = list((tmp_path / "home" / "alarm").glob("*.bin"))
            if files:
                break
            await asyncio.sleep(0.02)
        assert files[0].read_bytes() == b"alarm!"
    finally:
        await home.stop()
