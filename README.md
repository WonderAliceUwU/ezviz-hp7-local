# local-ezviz

Run your **EZVIZ HP7 video doorbell without the EZVIZ cloud**. A small server on your own network
takes the cloud's place: the doorbell logs in to it, and Home Assistant gets
video, unlock, events and two-way voice from it. Nothing has to leave your home.

> **Experimental.** Tested on one HP7 kit (indoor panel CS-HP7-R105-1W2TFC with
> outdoor station CS-HPD7-R105-1K3, EU region). Not affiliated with EZVIZ or Hikvision.
> Use it only with a doorbell you own.

## Why

The HP7 relies on the EZVIZ cloud for almost everything. If the panel restarts
without internet, it does not even open its local video ports, and voice goes
through EZVIZ's servers even when you are at home. If EZVIZ shuts its servers
down, the doorbell stops working. This project lets it work at home only.

## What works

| Feature | Without EZVIZ | How you use it |
|---|---|---|
| Live video | ✅ | Served by this server (`video_port`) → go2rtc → Home Assistant / Scrypted / Apple Home |
| Open the door / the gate | ✅ | Home Assistant buttons (MQTT) |
| Restart the panel | ✅ | Home Assistant button or control port, no EZVIZ needed |
| Events: calls, motion, detections, unlocks | ✅ | Home Assistant event entity and sensors (MQTT) |
| Two-way voice | ✅ | go2rtc script → Home Assistant card, Apple Home (via Scrypted) |
| Ring sensor | ⚠️ experimental | No real ring has been seen locally yet; the sensor guesses |
| EZVIZ app | ❌ in `local` mode | The app stops seeing the doorbell; that is the point |

## How it works

```
                 DNS: litedev.eu.ezvizlife.com → this server
 HP7 indoor panel ─────────────────────────────────────────────► local-ezviz (Docker)
   │  login (TCP 8666), messages (TCP 8820)                        │  │  │  │
   │  ◄── LAN video (panel 9010/9020) ─────────────────────────────┘  │  │  └─ MQTT → Home Assistant device
 outdoor station ─── voice (TCP 8850) ────────────────────────────────┘  └─ control port (127.0.0.1:8830)
                                                                             ▲
 go2rtc ◄── video and audio (TCP 8860)                                       │
 go2rtc ── extras/go2rtc/hp7_talk.py ── your voice ──────────────────────────┘
```

1. Your router's DNS sends the doorbell's cloud name to this server.
2. **`bridge` mode** (first): the server sits between the doorbell and EZVIZ,
   passes everything on and **learns** what it needs: the doorbell's keys, the
   LAN video key, EZVIZ's welcome messages and answers, the unlock order and the
   voice order.
3. **`local` mode**: the server answers everything itself with what it learned.
   EZVIZ is never contacted.

## Requirements

- An HP7 kit set up in the EZVIZ app and working (needed once, to learn).
- The indoor panel's **serial number** (`BC…`, 9 characters) and **verification
  code** (6 capital letters). Both are on the label of the **indoor panel**.
- A machine on the same network that runs Docker (a NAS, a Raspberry Pi, …),
  with a fixed address. Ports 8666, 8820, 8850 and 8860 must be free.
- A router (or DNS server) where you can add your own DNS entries.
- For Home Assistant: an MQTT broker (Mosquitto) and the MQTT integration.
- For voice: go2rtc (built into Home Assistant, or standalone) with ffmpeg.
- For video: go2rtc with ffmpeg (as for voice). No EZVIZ integration is needed.

## Install

### 1. Configuration

```bash
mkdir -p local-ezviz/data && cd local-ezviz
curl -LO https://raw.githubusercontent.com/WonderAliceUwU/local-ezviz/main/compose.yaml
curl -L -o data/config.json https://raw.githubusercontent.com/WonderAliceUwU/local-ezviz/main/config.example.json
```

Edit `data/config.json`:

```json
{
  "serial": "BC0000000",
  "code": "ABCDEF",
  "address": "192.168.1.10",
  "mode": "bridge",
  "media_port": 8850,
  "video_port": 8860,
  "mqtt": {"host": "127.0.0.1", "port": 1883, "username": "", "password": "", "language": "en"}
}
```

- `serial`, `code`: the **indoor panel's** serial and verification code.
- `address`: this machine's address, as the doorbell reaches it.
- `mqtt`: your broker. Remove the whole block if you don't use Home Assistant.

The data folder will hold the doorbell's keys. Keep it private:

```bash
chmod 700 data && chmod 600 data/config.json
```

### 2. Start the server

```bash
docker compose up -d
docker compose logs -f
```

It uses host networking, because the doorbell has to reach it directly.

On **TrueNAS SCALE** (Apps → Discover → Custom App), use the image
`ghcr.io/wonderaliceuwu/local-ezviz:latest` (or `wonderalice/ezviz-doorbell-server` on Docker Hub), enable *host network*, and mount a
dataset folder at `/data`.

Without Docker: `pip install -r requirements.txt && python -m hp7cloud data/config.json`.

### 3. DNS

In your router's DNS, add two entries pointing to the server's address:

| Name | Address |
|---|---|
| `litedev.eu.ezvizlife.com` | your server, e.g. 192.168.1.10 |
| `litedev.ezvizlife.com` | your server |

Outside Europe your doorbell may use another name. Check which one it looks up
in your router, add it, and set `"upstream"` in `config.json` to it.

The server itself asks a public DNS (1.1.1.1) for EZVIZ's real address, so the
bridge still reaches EZVIZ.

### 4. Let the doorbell connect

Restart the indoor panel: unplug it, or use *Restart* in the EZVIZ app. Within
a minute or two the log shows:

```
doorbell online (bridge)
```

The EZVIZ app and everything else keep working as before.

### 5. Teach it (bridge mode)

Most of what it needs is learned by itself as soon as the doorbell connects.
Two things have to happen once through EZVIZ while in `bridge` mode:

- **Open the door once** from the EZVIZ app (or the ezviz_hp7 integration).
  This teaches the unlock order.
- **Talk once** from the EZVIZ app (open the live view and press the
  microphone for a few seconds). This teaches the voice order.

Check what it has learned:

```bash
docker exec local-ezviz python -c "import json; print(sorted(json.load(open('/data/welcome.json'))))"
```

You should see `unlock` and `talk` in the list, besides the welcome messages and
`das`. `keys.json` should have `session` (the LAN video key).

### 6. Go local

Set `"mode": "local"` in `config.json` and restart the server
(`docker compose restart`). The doorbell reconnects in a few seconds, without
restarting it:

```
doorbell online (local)
```

To go back, set `"mode": "bridge"` and restart. The doorbell keeps working
in both modes.

## Home Assistant

### The device

With `mqtt` set, a device called **Doorbell (local)** appears by itself in
Home Assistant (Settings → Devices → MQTT). Set `"language": "es"` for Spanish names.

| Entity | What it does |
|---|---|
| `button.doorbell_local_open_door` | Opens the door (lock 2) |
| `button.doorbell_local_open_gate` | Opens the gate (lock 1) |
| `button.doorbell_local_restart` | Restarts the panel, back in about 40 s (a configuration entity: shown on the device page, not added to dashboards) |
| `event.doorbell_local_events` | Every event: `call`, `detected`, `alarm`, `unlock_answer`, `other`, with details |
| `binary_sensor.doorbell_local_ring` | On for 15 s when someone rings (experimental) |
| `binary_sensor.doorbell_local_motion` | On for 30 s on motion or detection |
| `sensor.doorbell_local_connection` | `local`, `bridge` or `offline` |

Example: a notification on motion.

```yaml
automation:
  - alias: Motion at the door
    triggers:
      - trigger: state
        entity_id: binary_sensor.doorbell_local_motion
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: Someone is at the door
```

### Video

With `video_port` set (8860 in the example), the server serves the panel's live
video and audio itself: H.264 720p and AAC 16 kHz, as MPEG-PS over TCP. It opens
the panel's LAN stream with the video key it keeps, so no EZVIZ account or other
integration is needed. Each client that connects gets its own stream from the
next keyframe. Add it to go2rtc:

```yaml
# go2rtc.yaml
streams:
  doorbell: ffmpeg:tcp://127.0.0.1:8860#video=copy#audio=aac
```

From there Home Assistant (WebRTC Camera card, or the Generic Camera with
go2rtc's RTSP URL), Scrypted and Apple Home can use `doorbell`. Set
`"video_sub": true` for the panel's lower-resolution stream.

### Voice

The voice goes from go2rtc to the outdoor speaker through this server, and the
street's microphone comes back the same way. It never leaves home.

1. Copy [`extras/go2rtc/hp7_talk.py`](extras/go2rtc/hp7_talk.py) next to your
   go2rtc config, e.g. `/config/hp7_talk.py` in Home Assistant. It needs
   Python 3.9+ and ffmpeg, both already in Home Assistant's container.
2. Add a two-way stream to go2rtc:

   ```yaml
   streams:
     doorbell_talk:
       - ffmpeg:tcp://127.0.0.1:8860#video=copy#audio=aac
       - ffmpeg:doorbell_talk#audio=opus
       - exec:python3 /config/hp7_talk.py#backchannel=1#killsignal=15#killtimeout=5
   ```

3. Open `doorbell_talk` with a card that supports the microphone, such as
   [WebRTC Camera](https://github.com/AlexxIT/WebRTC) with
   `media: video,audio,microphone`. The call opens when you start talking and
   hangs up after 45 s of silence or when you leave.

The script connects to the server's control port (`127.0.0.1:8830`), so it
must run on the same machine. Otherwise set `HP7_CONTROL=host:port`. If you
sound too quiet at the door, set `HP7_GAIN=2`.

### Apple Home

Use [Scrypted](https://www.scrypted.app/) with the HomeKit plugin, with the
camera pointing at go2rtc's RTSP stream. For the microphone button, install
[`extras/scrypted/intercom.ts`](extras/scrypted/intercom.ts) as a Scrypted
script, enable *Intercom* on the camera and restart the HomeKit plugin once.
Your voice goes from the Home app to go2rtc's `doorbell_talk` stream, then to
the doorbell.

## Configuration reference

| Key | Default | Meaning |
|---|---|---|
| `serial` | — | Indoor panel serial (`BC…`) |
| `code` | — | Indoor panel verification code (6 letters) |
| `address` | — | This machine's address on the LAN |
| `mode` | `bridge` | `bridge`, `local`, `auto` (local only while EZVIZ is down; untested) |
| `upstream` | `litedev.eu.ezvizlife.com` | EZVIZ's server for your region |
| `dns` | `1.1.1.1` | DNS used to find EZVIZ, bypassing your router |
| `lbs_port`, `das_port` | 8666, 8820 | Ports the doorbell connects to; don't change them |
| `media_port` | 0 (off) | Voice link from the outdoor station; 8850 recommended |
| `video_port` | 0 (off) | Live video and audio as MPEG-PS over TCP; 8860 recommended |
| `video_sub` | false | Use the panel's low-resolution stream |
| `station` | learned | Outdoor station serial; learned from the panel's messages |
| `alarm_port` | 0 (off) | In `local` mode, tell the panel this host is its alarm center (7400) and record what it sends there (experimental) |
| `control_port` | 8830 | Local API, on 127.0.0.1 only; 0 turns it off |
| `mqtt` | off | `host`, `port`, `username`, `password`, `prefix` (default `homeassistant`), `language` (`en`/`es`) |

Files in `data/`:

| File | Content |
|---|---|
| `config.json` | Your settings |
| `keys.json` | Keys the doorbell uses (private) |
| `welcome.json` | What EZVIZ said, to say it again in local mode (private) |
| `messages.jsonl` | Log of every message, both ways (private, rotates at 20 MB) |
| `media/` | Recordings of voice links not opened by `talk` |
| `alarm/` | What the panel sends to its alarm center, with `alarm_port` set |

## Control port

`127.0.0.1:8830` takes one JSON line per connection, so you can write your own tools:

| Request | Answer |
|---|---|
| `{"op": "state"}` | `{"ok": true, "connected": "local"}` |
| `{"op": "unlock", "lock": 2, "user": "Home"}` | `{"ok": true, "answer": {...}}` (lock 2 = door, 1 = gate) |
| `{"op": "reboot"}` | `{"ok": true}`; the panel restarts and logs in again in about 40 s |
| `{"op": "events"}` | `{"ok": true}`, then one JSON line per event while the link is open |
| `{"op": "talk"}` | `{"ok": true, "session": 3001}`, then audio both ways (below) |
| `{"op": "send", "topic": "…", "meta": {…}, "body": "hex"}` | Sends a raw message to the doorbell |

After `talk`, both sides send AAC-LC 16 kHz mono ADTS frames, each after a
2-byte big-endian length. The street's microphone comes to you, and you send
one frame back for each frame received. Closing the connection hangs up.

```bash
echo '{"op": "unlock", "lock": 2}' | nc -q 9 127.0.0.1 8830
```

## Privacy and security

- In `local` mode the doorbell's login, messages, events and voice stay at
  home. The server also turns off the panel's log upload to EZVIZ and points its
  connectivity check (and, with `alarm_port`, its alarm center) at itself. The
  panel still has internet access, though. For full privacy, block its internet
  in your router once you are in `local` mode.
- `data/` holds the doorbell's keys: keep it private and out of backups you share.
- The control port listens on 127.0.0.1 only. The voice port (8850) is open to
  your LAN, as the station has to reach it.

## Troubleshooting

- **The log never shows "doorbell online"**: check the DNS entries (`nslookup
  litedev.eu.ezvizlife.com` from another device should give your server), then
  restart the panel.
- **"could not read this login"**: the panel used a login layout the server does
  not know. It is saved privately in `data/unread.json`, and the panel goes on
  with EZVIZ.
- **Unlock or voice answers "no … order learned yet"**: in `bridge` mode, open
  the door or talk once through the EZVIZ app.
- **No video after switching to local**: check that `keys.json` has `session`.
  If not, run `bridge` for a few minutes, restart the panel and try again.
- **Something is wrong**: go back to `"mode": "bridge"` and restart the server.
  To leave entirely, remove the DNS entries and restart the panel.

## Roadmap

- Confirm and calibrate the ring sensor with a real ring in local mode.
- Understand what the panel sends to its alarm center (`alarm_port`) and turn
  it into events, likely including the ring.
- Snapshots and recorded clips.

## Development

```bash
pip install -r requirements_test.txt
python -m pytest -q
```

The tests simulate the doorbell and EZVIZ. Every push to `main` runs them and
publishes the image to `ghcr.io/wonderaliceuwu/local-ezviz` and Docker Hub
(`wonderalice/ezviz-doorbell-server`).

## Credits

- The HP7's newer login (secp384r1 key exchange, `hp7cloud/ecdh.py`) follows the
  layout worked out in
  [Rinascimento-Digitale/ezviz-rs2-local](https://github.com/Rinascimento-Digitale/ezviz-rs2-local) (MIT).
- The HP7's LAN video protocol (`hp7cloud/video.py`) was worked out by
  [albrzmr](https://github.com/albrzmr/ezviz_hp7) and vendored in
  [ezviz_hp7](https://github.com/Bobsilvio/ezviz_hp7) (MIT); this is a smaller asyncio version.

License: Apache 2.0.
