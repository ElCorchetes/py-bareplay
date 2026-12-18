# `carplay/ui`

Interfaz PyQt6. Todo el trabajo pesado (decodificación, conversión de color y
criptografía) ocurre fuera del hilo de la GUI.

- `__init__.py`: reexporta `CarPlayWindow` y `VideoCanvas`.
- `display_window.py`: ventana principal, `VideoCanvas`, captura táctil,
  barra flotante autocontrolada y diálogo de ajustes.
- `map_window.py`: segunda pantalla / cuadro de instrumentos (stream 111),
  paletas día/noche y tarjeta de canción.
- `frame_bridge.py`: convierte fotogramas AV a `QImage` en el hilo decodificador.
- `layout.py`: geometría compartida (`fit_video_rect`, `fit_card_rect`).
- `theme.py`: estilos de botón y flags de ventana compartidos.
- `song_card.py`: control de la tarjeta de canción con expiración por generación.
- `theme.py` y `song_card.py` no dependen del transporte.

Los ajustes se guardan en `data/` (ver `carplay/utils/paths.py`).
