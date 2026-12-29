#!/usr/bin/env python3
"""Microphone from go2rtc -> the HP7 outdoor speaker, through hp7-local-cloud. Nothing leaves home.

go2rtc starts it as a two-way audio source and writes the microphone to stdin
(G.711 A-law, 8 kHz):

    streams:
      doorbell_talk:
        - exec:python3 /config/hp7_talk.py#backchannel=1#killsignal=15#killtimeout=5

It opens the call when audio arrives, hangs up when stdin closes (or after
IDLE seconds of silence) and opens it again when you speak. Needs Python 3.9+
and ffmpeg; no other packages. Settings by environment variable:
HP7_CONTROL (host:port of the server's control port, default 127.0.0.1:8830),
HP7_GAIN (volume factor for your voice, default 1.0), HP7_LOG (log file).
"""
import json, logging, os, signal, socket, subprocess, sys, threading, time
from collections import deque

CONTROL = os.environ.get("HP7_CONTROL", "127.0.0.1:8830").rpartition(":")
CONTROL = (CONTROL[0] or "127.0.0.1", int(CONTROL[2]))
GAIN = float(os.environ.get("HP7_GAIN", "1.0"))
IDLE = 45.0          # seconds without voice before hanging up
VOICE = 300          # level (16-bit RMS) that counts as voice
SESSION = 290.0      # a call is renewed after this long
MAXQ = 24            # frames (64 ms each) waiting at most, about 1.5 s

log = logging.getLogger("hp7_talk")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    filename=os.environ.get("HP7_LOG") or None)


def alaw(byte: int) -> int:
    a = byte ^ 0x55
    seg, man = (a & 0x70) >> 4, (a & 0x0F) << 4
    value = man + 8 if seg == 0 else (man + 0x108) << (seg - 1)
    return value if a & 0x80 else -value


ALAW = [alaw(b) for b in range(256)]
stop, got = threading.Event(), threading.Event()
queue, level, last_voice = deque(maxlen=MAXQ), [0.0], [0.0]
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())


def encoder() -> subprocess.Popen:
    return subprocess.Popen(
        ["ffmpeg", "-v", "error", "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
         "-f", "alaw", "-ar", "8000", "-ac", "1", "-i", "pipe:0", "-af", f"volume={GAIN}",
         "-c:a", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1", "-flush_packets", "1", "-f", "adts", "pipe:1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)


def frames(read):
    """ADTS frames from a byte source."""
    data = b""
    while True:
        while len(data) >= 7:
            if data[0] != 0xFF or data[1] & 0xF6 != 0xF0:
                data = data[1:]
                continue
            size = (data[3] & 3) << 11 | data[4] << 3 | data[5] >> 5
            if size < 8 or len(data) < size:
                break
            yield data[:size]
            data = data[size:]
        chunk = read(8192)
        if not chunk:
            return
        data += chunk


def silence() -> bytes:
    out = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=1",
                          "-c:a", "aac", "-b:a", "32k", "-f", "adts", "pipe:1"], capture_output=True, check=True).stdout
    chunks = iter([out, b""])
    return list(frames(lambda _: next(chunks)))[5]


def microphone(enc: subprocess.Popen) -> None:
    fd = sys.stdin.fileno()
    try:
        while not stop.is_set():
            data = os.read(fd, 1600)
            if not data:
                break
            level[0] = (sum(ALAW[b] ** 2 for b in data) / len(data)) ** 0.5
            if level[0] > VOICE:
                last_voice[0] = time.monotonic()
            got.set()
            enc.stdin.write(data)
            enc.stdin.flush()
    except OSError as err:
        log.info("microphone closed: %s", err)
    stop.set()
    got.set()


class Call:
    """One call with the street through hp7-local-cloud's control port."""

    def __init__(self) -> None:
        self.sock = socket.create_connection(CONTROL, 3)
        self.sock.settimeout(10)
        self.file = self.sock.makefile("rb")
        self.sock.sendall(b'{"op": "talk"}\n')
        answer = json.loads(self.file.readline() or b"{}")
        if not answer.get("ok"):
            self.sock.close()
            raise ConnectionError(answer.get("error", "no answer"))

    def receive(self, timeout: float = 6) -> bytes | None:
        self.sock.settimeout(timeout)
        try:
            size = self.file.read(2)
            return self.file.read(int.from_bytes(size, "big")) if len(size) == 2 else None
        except OSError:
            return None

    def send(self, frame: bytes) -> None:
        self.sock.sendall(len(frame).to_bytes(2, "big") + frame)

    def close(self) -> None:
        self.sock.close()


def next_frame(quiet: bytes) -> bytes:
    while queue:
        frame, voice = queue.popleft()
        if len(queue) > 3 and voice < VOICE:
            continue  # catch up by skipping silence
        return frame
    return quiet


def call(quiet: bytes) -> str:
    started = time.monotonic()
    talk = Call()
    sent, why = 0, "microphone closed"
    try:
        log.info("call open in %.1f s", time.monotonic() - started)
        while not stop.is_set():
            if talk.receive() is None:  # one frame back for each frame from the street
                why = "hung up by the doorbell"
                break
            talk.send(next_frame(quiet))
            sent += 1
            now = time.monotonic()
            if now - max(last_voice[0], started) > IDLE:
                why = "nobody talking"
                break
            if now - started > SESSION - 5:
                why = "renewing"
                break
    finally:
        talk.close()
    log.info("call ended (%s): %d frames in %.0f s", why, sent, time.monotonic() - started)
    return why


def main() -> None:
    enc = encoder()
    threading.Thread(target=microphone, args=(enc,), daemon=True).start()

    def pump() -> None:
        for frame in frames(lambda n: os.read(enc.stdout.fileno(), n)):
            queue.append((frame, level[0]))

    threading.Thread(target=pump, daemon=True).start()
    quiet, failures, wait_for_voice = silence(), 0, False
    try:
        while not stop.is_set():
            got.wait()
            if wait_for_voice and time.monotonic() - last_voice[0] > 1:
                queue.clear()
                stop.wait(0.05)
                continue
            try:
                why = call(quiet)
                failures, wait_for_voice = 0, why in ("nobody talking", "hung up by the doorbell")
            except (OSError, ValueError) as err:
                failures += 1
                log.info("could not open the call (%d): %s", failures, err)
                stop.wait(min(2 ** failures, 30))
    finally:
        enc.kill()


if __name__ == "__main__":
    main()
