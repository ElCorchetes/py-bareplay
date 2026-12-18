# `carplay/ui`

PyQt6 interface. All heavy work (decoding, color conversion, and cryptography)
happens outside the GUI thread.

- `__init__.py`: re-exports `CarPlayWindow` and `VideoCanvas`.
- `display_window.py`: main window, `VideoCanvas`, touch capture, floating
  toolbar, and settings dialog.
- `map_window.py`: secondary screen/dashboard (stream 111), day/night palettes,
  and song card.
- `frame_bridge.py`: converts AV frames to `QImage` in the decoder thread.
- `layout.py`: shared geometry (`fit_video_rect`, `fit_card_rect`).
- `theme.py`: shared button styles and window flags.
- `song_card.py`: song card control with generation-based expiration.
- `theme.py` and `song_card.py` do not depend on transport.

Settings are stored in `data/` (see `carplay/utils/paths.py`).
