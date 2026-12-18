# `carplay/iap2`

Implementation of the iAP2 protocol (accessory control and CarPlay session).

- `__init__.py`: re-exports wire, messages, link, and session components.
- `wire.py`: link frames `0xFF 0x5A`, checksums, and CSM `0x40 0x40`.
- `link_engine.py`: sliding window, sequences, ACK/EAK, and retransmissions.
- `messages.py`: message identifiers and constructors
  (Identification, MFi, CarPlayStartSession, Wi-Fi, Now Playing).
- `session.py`: session state machine; connects iAP2 with MFi and AirPlay.
- `now_playing.py`: playback metadata (title, artist, time).
- `artwork.py`: block-based artwork reception and per-session `ArtworkStore`.

`session.py` is used in both wired and wireless modes; the transport is
injected through `send_raw_func`.
