# `carplay/airplay`

Servidor AirPlay 2 que el iPhone usa para enviar pantalla, audio y eventos HID.

- `__init__.py`: reexporta configuración, pairing, HID y receptores.
- `rtsp_server.py`: servidor RTSP del puerto 7000, canal de eventos cifrado,
  arranque/parada de los receptores y envío de toques y botones.
- `config.py`: configuración de pantalla, clúster, identidad Ed25519 y audio.
- `info_plist.py`: plist binario que responde a `GET /info`.
- `pair_setup.py` / `pair_verify.py`: emparejamiento SRP-6a y verificación X25519.
- `mfi_sap.py`: paso `POST /auth-setup` (MFi-SAP).
- `screen_receiver.py`: recepción TCP, descifrado y decodificación H.264
  (hardware cuando está disponible, CPU multihilo como respaldo).
- `audio_receiver.py`: recepción RTP/UDP, decodificación y salida a altavoces.
- `hid.py`: descriptores y reportes multitáctiles/volante.
- `timing.py`: reloj NTP para sincronizar el streaming.
- `resolution_scale.py`: límites y escalado porcentual de la resolución.

Los flujos de vídeo y audio se negocian en `SETUP`; la sesión se considera
activa al recibir `RECORD`.
