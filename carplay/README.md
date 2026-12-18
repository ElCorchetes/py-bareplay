# Paquete `carplay`

Núcleo del receptor. Cada subcarpeta es una capa del protocolo CarPlay y tiene
su propio `README.md` con el detalle de sus archivos:

| Carpeta | Responsabilidad |
| --- | --- |
| `crypto/` | Criptografía: SRP-6a, Curve25519, Ed25519, ChaCha20-Poly1305, TLV8. |
| `mfi/` | Autenticación MFi (local por software, remota o sintética). |
| `iap2/` | Enlace iAP2, sesión CarPlay, metadatos y carátulas. |
| `airplay/` | Servidor RTSP AirPlay 2, vídeo, audio, HID y plist `/info`. |
| `transport/` | USB, Bluetooth, Wi-Fi/hotspot y MPRIS por plataforma. |
| `ui/` | Ventanas PyQt6: pantalla principal, mapa/clúster y ajustes. |
| `utils/` | Rutas de estado, JSON compartido, plataforma y redacción de secretos. |
| `offline-mfi/` | Identidad MFi local (`identity.pk8` + `certificate.p7b`). |

El punto de entrada de la aplicación (`main.py`) y las herramientas
(`diagnostics.py`) viven fuera del paquete.

`__init__.py` declara la versión del paquete (`__version__`). La
orquestación de las conexiones inalámbrica y cableada vive en
`session_wiring.py`; `main.py` solo construye la UI y el servidor RTSP.
