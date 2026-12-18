# `carplay/iap2`

Implementación del protocolo iAP2 (control del accesorio y sesión CarPlay).

- `__init__.py`: reexporta wire, mensajes, enlace y sesión.
- `wire.py`: tramas de enlace `0xFF 0x5A`, suma de comprobación y CSM `0x40 0x40`.
- `link_engine.py`: ventana deslizante, secuencias, ACK/EAK y retransmisiones.
- `messages.py`: identificadores y constructores de mensajes
  (Identification, MFi, CarPlayStartSession, Wi-Fi, Now Playing).
- `session.py`: máquina de estados de la sesión; conecta iAP2 con MFi y AirPlay.
- `now_playing.py`: metadatos de reproducción (título, artista, tiempo).
- `artwork.py`: recepción por bloques de carátulas y `ArtworkStore` por sesión.

`session.py` se usa tanto en modo cable como inalámbrico; el transporte se
inyecta mediante `send_raw_func`.
