# `carplay/utils`

Utilidades transversales, sin dependencias de protocolo.

- `__init__.py`: reexporta helpers de plataforma y `start_daemon_timer`.
- `paths.py`: única fuente de verdad para `data/` y `assets/`;
  `CARPLAY_DATA_DIR` permite mover el estado.
- `json_store.py`: lectura/escritura JSON tolerante a fallos usada por ajustes,
  identidad y pairings.
- `platform.py`: detección de sistema operativo, interfaces, IPv4/IPv6,
  servicios Apple en Windows y disponibilidad de herramientas.
- `redact.py`: enmascara identificadores y secretos en consola, UI e informes;
  un único punto de salida para todo el texto emitido.
