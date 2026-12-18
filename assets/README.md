# `assets`

Binary resources that the application loads at runtime.

- This folder contains one binary: the libusb DLL for Windows, used as the
  `pyusb` backend. It is searched here first
  (see `_get_pyusb_backend` in `carplay/transport/linux_usb.py`).

On Linux, the system libusb is used, so this file is not involved.
