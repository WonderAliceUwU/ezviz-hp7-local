<div align="center">

# 🔔 ezviz-hp7-local

**Your EZVIZ HP7 video doorbell, without the EZVIZ cloud.**

A small server on your own network takes the cloud's place. The doorbell logs in to it,
and Home Assistant gets live video, two-way voice, the ring, motion and the locks from it.
Nothing leaves your home, and the doorbell keeps working with its internet blocked.

[![Docker image](https://github.com/WonderAliceUwU/ezviz-hp7-local/actions/workflows/docker.yml/badge.svg)](https://github.com/WonderAliceUwU/ezviz-hp7-local/actions/workflows/docker.yml)
[![GHCR](https://img.shields.io/badge/ghcr.io-ezviz--hp7--local-2496ED?logo=docker&logoColor=white)](https://github.com/WonderAliceUwU/ezviz-hp7-local/pkgs/container/ezviz-hp7-local)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-MQTT%20discovery-41BDF5?logo=homeassistant&logoColor=white)](#-home-assistant)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

</div>

> [!WARNING]
> **Experimental.** Tested on one HP7 kit (indoor panel CS-HP7-R105-1W2TFC with outdoor
> station CS-HPD7-R105-1K3, EU region). Not affiliated with EZVIZ or Hikvision. Use it only
> with a doorbell you own.

## ✨ Why

The HP7 depends on the EZVIZ cloud for almost everything:

- 🌐 **Restarted without internet**, the panel doesn't even open its local video ports.
- 🗣️ **Your voice travels through EZVIZ's servers**, even when you're standing at home.
- 🐢 **Rings arrive late**: integrations ask the cloud every few seconds and can miss them.
- 🪦 **If EZVIZ shuts down its servers**, the doorbell stops working.

With this server the doorbell works at home only, faster than before.

## ✅ What works

| | Feature | Without internet | Notes |
|---|---|:---:|---|
| 📹 | Live video and audio | ✅ | H.264 720p + AAC, in sync, through go2rtc |
| 🗣️ | Two-way voice | ✅ | Home Assistant card and Apple Home (via Scrypted) |
| 🔔 | Ring | ✅ | Reaches Home Assistant ~2 s after the press |
| 🏃 | Motion and person detection | ✅ | Instant, pushed by the panel |
| 🚪 | Open the door / the gate | ✅ | Home Assistant buttons |
| 🔄 | Restart the panel | ✅ | Home Assistant button or control port |
| 🕒 | Time sync | ✅ | The server answers the panel's time requests |
| 📱 | EZVIZ app | ❌ | In `local` mode the app no longer sees the doorbell. That's the point. |

## ⚙️ How it works

```mermaid
flowchart LR
    panel["🏠 HP7 indoor panel"]
    station["🚪 Outdoor station"]
    server["🖥️ ezviz-hp7-local<br/>(Docker)"]
    go2rtc["🎥 go2rtc"]
    ha["🏡 Home Assistant"]
    apple["🍎 Apple Home<br/>(Scrypted)"]

    panel -- "login 8666 · messages 8820" --> server
    server -- "LAN video 9010/9020" --> panel
    station -- "voice 8850" --> server
    server -- "video + audio 8860" --> go2rtc
    go2rtc -- "your voice · hp7_talk.py" --> server
    server -- "MQTT: ring, motion, locks" --> ha
    go2rtc --> ha
    go2rtc --> apple
```

1. Your router's DNS sends the doorbell's cloud name to this server.
2. **`bridge` mode** (first, once): the server sits between the doorbell and EZVIZ,
   passes everything on and **learns** what it needs: the doorbell's keys, the LAN
   video key, EZVIZ's welcome messages and answers, the unlock order and the voice order.
3. **`local` mode** (from then on): the server answers everything itself with what it
   learned. EZVIZ is never contacted, and you can block the doorbell's internet.

## 📋 Requirements

- An HP7 kit set up in the EZVIZ app and working. This is needed once, to learn.
- The indoor panel's **serial number** (`BC…`, 9 characters) and **verification code**
  (6 capital letters), both on the label of the **indoor panel**.
- A machine on the same network that runs Docker (a NAS, a Raspberry Pi, …) with a fixed
  address. Ports 8666, 8820, 8850 and 8860 must be free.
- A router or DNS server where you can add your own DNS entries.
- For Home Assistant: an MQTT broker (Mosquitto) and the MQTT integration.
- For video and voice: [go2rtc](https://github.com/AlexxIT/go2rtc) with ffmpeg (built into
  Home Assistant, or standalone). No EZVIZ integration or account is needed.

## 🚀 Install

### 1. Configuration

```bash
mkdir -p ezviz-hp7-local/data && cd ezviz-hp7-local
curl -LO https://raw.githubusercontent.com/WonderAliceUwU/ezviz-hp7-local/main/compose.yaml
curl -L -o data/config.json https://raw.githubusercontent.com/WonderAliceUwU/ezviz-hp7-local/main/config.example.json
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

> [!IMPORTANT]
> The data folder will hold the doorbell's keys. Keep it private:
> `chmod 700 data && chmod 600 data/config.json`

### 2. Start the server

```bash
docker compose up -d
docker compose logs -f
```

It uses host networking, because the doorbell has to reach it directly.

<details>
<summary><b>TrueNAS SCALE, Docker Hub, or without Docker</b></summary>

- **TrueNAS SCALE** (Apps → Discover → Custom App): image
  `ghcr.io/wonderaliceuwu/ezviz-hp7-local:latest`, enable *host network*, and mount a
  dataset folder at `/data`.
- **Docker Hub**: the same image is published as `wonderalice/ezviz-doorbell-server`.
- **Without Docker**: `pip install -r requirements.txt && python -m hp7cloud data/config.json`.

</details>

### 3. DNS

In your router's DNS, add two entries pointing to the server's address:

| Name | Address |
|---|---|
| `litedev.eu.ezvizlife.com` | your server, e.g. 192.168.1.10 |
| `litedev.ezvizlife.com` | your server |

Outside Europe your doorbell may use another name. Check which one it looks up in your
router, add it, and set `"upstream"` in `config.json` to it. The server itself asks a
public DNS (1.1.1.1) for EZVIZ's real address, so the bridge can still reach EZVIZ.

### 4. Let the doorbell connect

Restart the indoor panel: unplug it, or use *Restart* in the EZVIZ app. Within a minute
or two the log shows:

```
doorbell online (bridge)
```

The EZVIZ app and everything else keep working as before.

### 5. Teach it (bridge mode)

Most of what it needs is learned automatically once the doorbell connects. Two things
have to happen once through EZVIZ while in `bridge` mode:

- 🚪 **Open the door once** from the EZVIZ app. This teaches the unlock order.
- 🗣️ **Talk once** from the EZVIZ app: open the live view and hold the microphone for a
  few seconds. This teaches the voice order.

Check what it has learned:

```bash
docker exec ezviz-hp7-local python -c "import json; print(sorted(json.load(open('/data/welcome.json'))))"
```

You should see `unlock` and `talk` in the list, as well as the welcome messages and
`das`. `keys.json` should contain `session`, the LAN video key.

### 6. Go local 🎉

Set `"mode": "local"` in `config.json` and restart the server (`docker compose restart`).
The doorbell reconnects in a few seconds, without being restarted:

```
doorbell online (local)
```

Now **block the doorbell's internet** in your router (parental controls or a firewall
rule for the indoor panel's MAC address). Everything keeps working, including after the
panel restarts. To go back, set `"mode": "bridge"`, unblock it and restart the server.

## 🏡 Home Assistant

### The device

With `mqtt` set, a device called **Doorbell (local)** appears automatically in Home
Assistant (Settings → Devices → MQTT). Set `"language": "es"` for Spanish names.

| Entity | What it does |
|---|---|
| `button.doorbell_local_open_door` | Opens the door (lock 2) |
| `button.doorbell_local_open_gate` | Opens the gate (lock 1) |
| `button.doorbell_local_restart` | Restarts the panel, back in about 40 s. It's a configuration entity: it stays on the device page and off your dashboards. |
| `event.doorbell_local_events` | Every event: `call`, `detected`, `alarm`, `unlock_answer`, `other`, with details |
| `binary_sensor.doorbell_local_ring` | On for 15 s when someone rings |
| `binary_sensor.doorbell_local_motion` | On for 30 s on motion or detection |
| `sensor.doorbell_local_connection` | `local`, `bridge` or `offline` |

<details>
<summary><b>Example: a notification when someone rings</b></summary>

```yaml
automation:
  - alias: Someone at the door
    triggers:
      - trigger: state
        entity_id: binary_sensor.doorbell_local_ring
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: 🔔 Someone is ringing the doorbell
```

</details>

### 📹 Video

With `video_port` set (8860 in the example), the server serves the panel's live video
and audio itself: H.264 720p and AAC 16 kHz, as MPEG-PS over TCP, with the panel's own
timestamps, so they stay in sync. It opens the panel's LAN stream with the video key it
keeps. Each client that connects gets its own stream from the next keyframe.

```yaml
# go2rtc.yaml
streams:
  doorbell: ffmpeg:tcp://127.0.0.1:8860#video=copy#audio=aac
```

From there, Home Assistant (WebRTC Camera card, or the Generic Camera with go2rtc's
RTSP URL), Scrypted and Apple Home can use `doorbell`. Set `"video_sub": true` for the
panel's lower-resolution stream.

### 🗣️ Voice

Your voice goes from go2rtc to the outdoor speaker through this server, and the street's
microphone comes back the same way. It never leaves home.

1. Copy [`extras/go2rtc/hp7_talk.py`](extras/go2rtc/hp7_talk.py) next to your go2rtc
   config, e.g. `/config/hp7_talk.py` in Home Assistant. It needs Python 3.9+ and
   ffmpeg, both already in Home Assistant's container.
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
   `media: video,audio,microphone`. The call opens when you start talking and hangs up
   after 45 s of silence or when you leave.

The script connects to the server's control port (`127.0.0.1:8830`), so it must run on
the same machine. Otherwise set `HP7_CONTROL=host:port`. If you sound too quiet at the
door, set `HP7_GAIN=2`.

### 🍎 Apple Home

Use [Scrypted](https://www.scrypted.app/) with the HomeKit plugin, with the camera
pointing at go2rtc's RTSP stream.

- **Microphone button:** install [`extras/scrypted/intercom.ts`](extras/scrypted/intercom.ts)
  as a Scrypted script, enable *Intercom* on the camera and restart the HomeKit plugin
  once. Your voice goes from the Home app to go2rtc's `doorbell_talk`, then to the
  doorbell.
- **Ring:** publish `binary_sensor.doorbell_local_ring` to an MQTT topic that Scrypted's
  doorbell button listens to, for example with an automation that sends `ON`/`OFF`.

## 🔧 Reference

<details>
<summary><b>Configuration keys</b></summary>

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

</details>

<details>
<summary><b>Files in <code>data/</code></b></summary>

| File | Content |
|---|---|
| `config.json` | Your settings |
| `keys.json` | Keys the doorbell uses (private) |
| `welcome.json` | What EZVIZ said, to say it again in local mode (private) |
| `messages.jsonl` | Log of every message, both ways (private, rotates at 20 MB) |
| `media/` | Recordings of voice links not opened by `talk` |
| `alarm/` | What the panel sends to its alarm center, with `alarm_port` set |

</details>

<details>
<summary><b>Control port (local API)</b></summary>

`127.0.0.1:8830` takes one JSON line per connection, so you can write your own tools:

| Request | Answer |
|---|---|
| `{"op": "state"}` | `{"ok": true, "connected": "local"}` |
| `{"op": "unlock", "lock": 2, "user": "Home"}` | `{"ok": true, "answer": {...}}` (lock 2 = door, 1 = gate) |
| `{"op": "reboot"}` | `{"ok": true}`; the panel restarts and logs in again in about 40 s |
| `{"op": "events"}` | `{"ok": true}`, then one JSON line per event while the link is open |
| `{"op": "talk"}` | `{"ok": true, "session": 3001}`, then audio both ways (below) |
| `{"op": "send", "topic": "…", "meta": {…}, "body": "hex"}` | Sends a raw message to the doorbell |

After `talk`, both sides send AAC-LC 16 kHz mono ADTS frames, each after a 2-byte
big-endian length. The street's microphone comes to you, and you send one frame back
for each frame received. Closing the connection hangs up.

```bash
echo '{"op": "unlock", "lock": 2}' | nc -q 9 127.0.0.1 8830
```

</details>

## 🔒 Privacy and security

- In `local` mode the doorbell's login, messages, events, video and voice stay at home.
  The server also turns off the panel's log upload, and points its connectivity check,
  relay servers, API host and (with `alarm_port`) alarm center at itself.
- Block the doorbell's internet in your router once you're in `local` mode. It's the
  only way to be sure nothing else goes out.
- `data/` holds the doorbell's keys: keep it private and out of backups you share.
- The control port listens on 127.0.0.1 only. The voice port (8850) and video port (8860)
  are open to your LAN, because the station and go2rtc have to reach them.

## 🩺 Troubleshooting

<details>
<summary><b>The log never shows "doorbell online"</b></summary>

Check the DNS entries (`nslookup litedev.eu.ezvizlife.com` from another device should
give your server), then restart the panel.

</details>

<details>
<summary><b>"could not read this login"</b></summary>

The panel used a login layout the server doesn't know. It's saved privately in
`data/unread.json`, and the panel carries on with EZVIZ.

</details>

<details>
<summary><b>Unlock or voice answers "no … order learned yet"</b></summary>

In `bridge` mode, open the door or talk once through the EZVIZ app.

</details>

<details>
<summary><b>No video after switching to local</b></summary>

Check that `keys.json` contains `session`. If not, run in `bridge` mode for a few minutes,
restart the panel and try again. Right after the panel restarts, video and voice need
about a minute before they answer.

</details>

<details>
<summary><b>Something is wrong</b></summary>

Go back to `"mode": "bridge"`, unblock the doorbell's internet and restart the server.
To stop using this entirely, remove the DNS entries and restart the panel.

</details>

## 🗺️ Roadmap

- Snapshots and recorded clips.
- Understand what the panel sends to its alarm center (`alarm_port`).
- Other EZVIZ intercoms that share the HP7's firmware.

## 🧑‍💻 Development

```bash
pip install -r requirements_test.txt
python -m pytest -q
```

The tests simulate the doorbell, the outdoor station and EZVIZ. Every push to `main`
runs them and publishes the image to `ghcr.io/wonderaliceuwu/ezviz-hp7-local` (and Docker
Hub, when its token is set).

## 🙏 Credits

- The HP7's newer login (secp384r1 key exchange, `hp7cloud/ecdh.py`) follows the layout
  worked out in
  [Rinascimento-Digitale/ezviz-rs2-local](https://github.com/Rinascimento-Digitale/ezviz-rs2-local) (MIT).
- The HP7's LAN video protocol (`hp7cloud/video.py`) was worked out by
  [albrzmr](https://github.com/albrzmr/ezviz_hp7) and vendored in
  [ezviz_hp7](https://github.com/Bobsilvio/ezviz_hp7) (MIT); this is a smaller asyncio version.

<div align="center">

Licensed under [Apache 2.0](LICENSE) · Made to keep a front door at home 🏠

</div>
