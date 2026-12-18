<div align="center">

<img src="assets/readme/logo.png" alt="py-bareplay logo" width="160">

# py-bareplay

An open-source **CarPlay receiver** built with Python and PyQt6 for PC, Linux, and Raspberry Pi — **no commercial dongle or physical MFi chip required**.

[Features](#features) | [How it works](#how-it-works) | [Compatibility](#compatibility) | [Requirements and installation](#requirements-and-installation) | [Command-line options](#command-line-options) | [Remote control API](#remote-control-api)

</div>

> [!WARNING]
> **Important:** This project is a quick port created with the help of AI and may contain errors or unexpected behavior. It is based entirely on [shihabal3amri/DiPlay](https://github.com/shihabal3amri/DiPlay).

## Features

### 1. Main window (`CarPlayWindow`)

![Main CarPlay window showing the map, media controls, and floating toolbar](assets/readme/main.png)

- H.264 CarPlay video rendering with multitouch and mouse support. Touch and mouse input is sent directly to the iPhone as HID events.
- A **floating settings button (⚙)** opens a quick-controls bar:
  - **Window controls:** Minimize, toggle window borders or fullscreen, and hide the toolbar.
  - **Car and media controls:** Previous/next track (when media is playing), Home, Siri, and more.
  - **Settings:** Open the settings dialog.

### 2. Settings dialog (`SettingsDialog`)
<div align="center">

![CarPlay settings dialog](assets/readme/settings.png)

</div>
Settings are organized into three expandable sections:

- **General settings:**
  - *Display and video:* Resolution (`width × height`), target FPS (30/60), bitrate (kbps or automatic), aspect mode (such as `fit`), hardware acceleration (`hw_accel`), low latency (`low_latency`), and fullscreen on startup.
  - *Audio and microphone:* Select an output device (WASAPI on Windows; PipeWire/PulseAudio on Linux) and enable or select a microphone for Siri, calls, and voice notes.
  - *Map window:* Use the “Map window…” shortcut to open or configure the second display.
- **Advanced settings:** Configure the Wi-Fi hotspot (SSID, password, 5 GHz channel, interface, and automatic startup).
- **Keyboard shortcuts:** Capture and customize shortcuts (Home, Siri, media, fullscreen, and more), or restore the defaults.

### 3. Map / cluster window (`CarPlayMapWindow`) *(Experimental)*

![CarPlay map and dashboard view](assets/readme/dash-view.png)

A separate window that uses CarPlay stream `111` for the instrument cluster:

- **Quick-controls toolbar:**
  - *Aspect ratio:* Open `MapSettingsDialog` to set the aspect ratio (for example, `8:3`), stream resolution (for example, `1600x600`), and background color (custom or automatic).
  - *Pin / Normal:* Keep the window above other windows (`always_on_top`).
  - *Card / Window:* Switch between frameless and standard window modes.
  - *Fullscreen:* Show the map in fullscreen.
  - *Appearance:* Switch between **Day / Night** palettes.
- **Song card (`song_card.py`):** Display information about the currently playing track as an overlay that disappears automatically.

### 4. Web panel and HTTP API

The built-in web panel lets you check the connection, control navigation and media, adjust audio, edit settings, and restart the app from a browser. The HTTP API exposes the same controls using JSON.

[See the command-line options and API endpoint details](#remote-control-api).

## How it works

### Software MFi authentication

The receiver uses a certificate (`certificate.p7b`) and a private key (`identity.pk8`) in `carplay/offline-mfi/` to sign the **ECDSA P-256** cryptographic challenges requested by the iPhone. A remote signing server is also supported through `--mfi-remote`.

- If `identity.pk8` and `certificate.p7b` are present, they are loaded automatically.
- If they are missing, the application generates a synthetic self-signed identity. This is useful for local development and testing, but iOS will not accept it as a real CarPlay accessory without warnings.

### Connection flow

1. **Discovery and connection:** Wired via USB (`usbmuxd` and the `cdc_ncm` network interface), or wireless via Bluetooth RFCOMM and a Wi-Fi access point.
2. **iAP2 and MFi:** Device identification, MFi certificate validation, and CarPlay session startup (`0x4301`).
3. **AirPlay 2 (port 7000):** SRP-6a / X25519 pairing, RTSP negotiation, H.264 video streaming (decrypted with ChaCha20-Poly1305), RTP audio over UDP, and a touch/HID event channel.

## Compatibility

| Platform | Support | USB | Wireless (Wi-Fi + Bluetooth) | Notes |
| ----- | ----- | ----- | ----- | ----- |
| **Linux** (Ubuntu, Debian, Arch, Raspberry Pi OS) | ✅ Full | ✅ Yes | ✅ Yes | Primary development platform. |
| **Windows 10 / 11** | ⚠️ Partial | ❌ No | ✅ Yes | USB mode does not work because Apple's driver does not open the NCM network interface. |
| **macOS** | ❌ No | ❌ No | ❌ No | Transport support has not been implemented in this project. |

## Requirements and installation

### 1. Python and dependencies

- **Python 3.11+**
- Dependencies are listed in `requirements.txt` (`PyQt6`, `av`, `cryptography`, `pycryptodome`, `sounddevice`, `zeroconf`, `pyusb`, `psutil`, and others).

```bash
pip install -r requirements.txt
```

### 2. Additional Linux tools

In addition to `usbmuxd`, **NetworkManager** (`nmcli`), and **BlueZ**, Linux uses:

- `iw`, `wpa_cli`, `iptables`, and `iproute2` for managing the 5 GHz hotspot, routing on the `10.42.0.0/24` subnet, and pausing Wi-Fi scanning during streaming.
- `CARPLAY_WIFI_REGDOMAIN` to set the Wi-Fi regulatory domain. It defaults to `ES` and is used to configure 5 GHz channels correctly.

### 3. MFi identity (`carplay/offline-mfi/`)

> [!IMPORTANT]
> A valid accessory identity is needed for iOS to recognize the receiver as a CarPlay accessory. The files `identity.pk8` and `certificate.p7b` are **not included** in this repository. Place an authorized copy in `carplay/offline-mfi/`, or configure a remote signing server with `--mfi-remote`. Without a valid identity, the app can use a synthetic one for development, but iOS may reject it. These files contain a private key; do not publish or share them.

You can obtain it, with proper permission, by extracting the `diplay` APK; you will find it in the `assets` folder. Note: Extracting it from there is not a requirement—you can obtain it from other sources.

To configure a locally authorized identity:

1. Obtain `identity.pk8` and `certificate.p7b` from a source that authorizes you to use them.
2. Place both files in `carplay/offline-mfi/`.
3. Start the app; it detects the files automatically. You can also specify their directory with `--mfi-dir`.

## Acknowledgements and notices

This project is based on [DiPlay](https://github.com/shihabal3amri/DiPlay). Preserve the applicable upstream license and attribution notices when distributing modifications. CarPlay and its icon belong to Apple Inc.; this project is not affiliated with or endorsed by Apple.

## Command-line options (`python main.py ...`)

Command-line options override values saved in `data/carplay_settings.json`:

- **Connection and networking:**
  - `--mode {wifi,usb,all}` (defaults to `all` on Linux and `wifi` on Windows).
  - `--port` (AirPlay RTSP port; default: `7000`).
  - `--iphone-ip` (iPhone IP address for direct reverse activation).
  - `--wifi-ssid`, `--wifi-password`, `--wifi-channel` (for example, `auto`, `36`, `44`, or `149`), `--wifi-iface`, and `--no-auto-hotspot`.
  - `--iphone-bt-address` (iPhone Bluetooth MAC address; use this to disable auto-detection).
- **Display and device:**
  - `--width`, `--height`, and `--fps`.
  - `--device-name` (name advertised to the iPhone; default: `CarPlay Linux`).
  - `--cluster-map` / `--no-cluster-map` (enable or disable the secondary map window).
- **MFi authentication:**
  - `--mfi-dir` (directory containing `identity.pk8` and `certificate.p7b`).
  - `--mfi-remote` (URL of a remote MFi server).
- **HTTP remote control:**
  - `--control-host`, `--control-port`, and `--control-token` (HTTP control server; defaults to `127.0.0.1:8765`).

## Remote control API

The web panel is served at `http://127.0.0.1:8765/` by default. When the control server is bound to an address other than localhost, configure a token with `--control-token` (or `CARPLAY_CONTROL_TOKEN`). Send it in the `X-Control-Token` header.

### JSON request structure by endpoint

#### 1. Navigation and buttons (`POST /api/input`)

Simulates the car's HID D-pad/knob and physical buttons:

```json
{
  "action": "up",
  "steps": 1
}
```

- `action` *(required string)*:
  - Directions: `"up"`, `"down"`, `"left"`, `"right"` (translated into HID wheel deltas).
  - Buttons: `"select"` (Enter), `"back"` (Back/Escape), `"home"`, `"siri"`.
- `steps` *(optional integer, 1–10)*: number of steps for directional actions. Values are clamped to this range.

#### 2. Media control (`POST /api/media`)

Controls current playback:

```json
{
  "action": "play_pause"
}
```

- `action` *(required string)*: `"play"`, `"pause"`, `"play_pause"`, `"next"`, or `"previous"`.

#### 3. Live audio settings (`PATCH /api/audio`)

Changes audio volumes and output immediately, without affecting video or requiring an app restart:

```json
{
  "music_volume": 45,
  "app_volume": 70,
  "audio_output": "HDMI TV"
}
```

- `music_volume` *(integer)*: music volume.
- `app_volume` *(integer)*: app, voice, and navigation volume.
- `audio_output` *(string)*: output device name.

#### 4. General settings (`PATCH /api/settings`)

Updates settings from `carplay_settings.json`. Send only the keys you want to change:

```json
{
  "width": 1920,
  "height": 1080,
  "fps": 60,
  "aspect_mode": "fit",
  "music_volume": 60
}
```

- **Video and window:** `width` *(integer)*, `height` *(integer)*, `fps` *(integer)*, `bitrate_kbps` *(integer)*, `low_latency` *(boolean)*, `resolution_percent` *(integer; scale relative to the base resolution)*, `aspect_mode` *(`"fit"` or `"fill"`)*, `hw_accel` *(boolean)*, `frameless` *(boolean)*, `fullscreen` *(boolean)*.
- **Networking and Bluetooth:** `wifi_ssid` *(string)*, `wifi_password` *(string; sending `"***"` leaves the saved password unchanged)*, `wifi_channel` *(integer)*, `wifi_interface` *(string)*, `auto_hotspot` *(boolean)*, `iphone_bt_address` *(string)*.
- **Audio and microphone:** `audio_output` *(string)*, `microphone_enabled` *(boolean)*, `microphone_input` *(string)*, `music_volume` *(integer)*, `app_volume` *(integer)*.
- **Note:** Audio changes are applied immediately. Display, hotspot, and microphone changes may require a new connection or restart; the response includes `restart_required` when applicable.
