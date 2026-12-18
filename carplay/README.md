# `carplay` package

Receiver core. Each subfolder is a CarPlay protocol layer and has its own
`README.md` describing its files:

| Folder | Responsibility |
| --- | --- |
| `crypto/` | Cryptography: SRP-6a, Curve25519, Ed25519, ChaCha20-Poly1305, TLV8. |
| `mfi/` | MFi authentication (software-local, remote, or synthetic). |
| `iap2/` | iAP2 link, CarPlay session, metadata, and artwork. |
| `airplay/` | AirPlay 2 RTSP server, video, audio, HID, and `/info` plist. |
| `transport/` | Platform USB, Bluetooth, Wi-Fi/hotspot, and MPRIS links. |
| `ui/` | PyQt6 windows: main screen, map/cluster, and settings. |
| `utils/` | State paths, shared JSON, platform detection, and secret redaction. |
| `offline-mfi/` | Local MFi identity (`identity.pk8` + `certificate.p7b`). |

The application entry point (`main.py`) and diagnostic tools
(`diagnostics.py`) live outside the package.

`__init__.py` declares the package version (`__version__`). Wireless and wired
connection orchestration lives in `session_wiring.py`; `main.py` only builds
the UI and RTSP server.
