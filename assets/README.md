# `assets`

Recursos binarios que la aplicación carga en tiempo de ejecución.

- Esta carpeta contiene un único binario: la DLL de libusb para Windows, backend
  de `pyusb`. Se busca aquí primero
  (ver `_get_pyusb_backend` en `carplay/transport/linux_usb.py`).

En Linux se usa el libusb del sistema, por lo que este archivo no interviene.
