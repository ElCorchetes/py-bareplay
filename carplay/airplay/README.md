# `carplay/airplay`

AirPlay 2 server used by the iPhone to send the screen, audio, and HID events.

- `__init__.py`: re-exports configuration, pairing, HID, and receivers.
- `rtsp_server.py`: port 7000 RTSP server, encrypted event channel,
  receiver startup/shutdown, and touch/button forwarding.
- `config.py`: screen, cluster, Ed25519 identity, and audio configuration.
- `info_plist.py`: binary plist that responds to `GET /info`.
- `pair_setup.py` / `pair_verify.py`: SRP-6a pairing and X25519 verification.
- `mfi_sap.py`: `POST /auth-setup` step (MFi-SAP).
- `screen_receiver.py`: TCP reception, decryption, and H.264 decoding
  (hardware when available, multithreaded CPU as fallback).
- `audio_receiver.py`: RTP/UDP reception, decoding, and speaker output.
- `hid.py`: multitouch and steering-wheel descriptors and reports.
- `timing.py`: NTP clock for stream synchronization.
- `resolution_scale.py`: resolution limits and percentage scaling.

Video and audio streams are negotiated in `SETUP`; the session is considered
active when `RECORD` is received.
