# `carplay/transport`

Physical links, local networking, and operating system services.

- `__init__.py`: re-exports the public Linux transport classes.
- `linux_usb.py`: iPhone USB detection, `Vendor Request 0x52`, switch to the
  NCM configuration, and usbmuxd/carkit client handling.
- `usbmux_v2.py`: USBMUX v2 implementation over the USB bulk channel (needed
  when the iPhone is already in CarPlay mode and classic usbmuxd cannot see it).
- `usb_monitor.py`: USB polling thread that reports status and requests the
  carkit session.
- `linux_wifi.py`: hotspot using `nmcli`, Bonjour `_airplay._tcp` publishing,
  `_carplay-ctrl._tcp` probing, 5 GHz channels, and client monitoring.
- `linux_bluetooth.py`: BlueZ pairing agent and RFCOMM server.
- `windows_wifi.py`: Windows mobile hotspot (WinRT), channel, BSSID, and IP.
- `windows_bluetooth.py`: Winsock RFCOMM, pairing, and local MAC address.
- `windows_wireless.py`: arguments and preparation for Windows wireless mode.
- `mpris_server.py`: `org.mpris.MediaPlayer2` over D-Bus (Linux).
- `scan_pause.py`: pauses Wi-Fi scanning while streaming.
- `ownership.py`: only one transport is active; a new bridge cannot replace it.
