# `carplay/transport`

Enlaces físicos, red local y servicios del sistema operativo.

- `__init__.py`: reexporta las clases públicas de transporte Linux.
- `linux_usb.py`: detección de iPhone por USB, `Vendor Request 0x52`, cambio a
  la configuración NCM y cliente usbmuxd/cliente carkit.
- `usbmux_v2.py`: implementación USBMUX v2 sobre el canal bulk USB (necesaria
  cuando el iPhone ya está en modo CarPlay y usbmuxd clásico no lo ve).
- `usb_monitor.py`: hilo de sondeo USB que emite estado y pide la sesión carkit.
- `linux_wifi.py`: hotspot con `nmcli`, publicación Bonjour `_airplay._tcp`,
  sonda `_carplay-ctrl._tcp`, canales 5 GHz y monitor de clientes.
- `linux_bluetooth.py`: agente de emparejamiento BlueZ y servidor RFCOMM.
- `windows_wifi.py`: hotspot móvil de Windows (WinRT), canal, BSSID e IP.
- `windows_bluetooth.py`: RFCOMM sobre Winsock, emparejamiento y MAC local.
- `windows_wireless.py`: argumentos y preparación del modo inalámbrico Windows.
- `mpris_server.py`: `org.mpris.MediaPlayer2` en D-Bus (Linux).
- `scan_pause.py`: pausa el escaneo Wi-Fi mientras hay streaming.
- `ownership.py`: un solo transporte activo; un puente nuevo no puede relevarlo.
