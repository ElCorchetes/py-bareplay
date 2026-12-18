# `carplay/crypto`

Criptografía pura del protocolo, sin estado de aplicación.

- `airplay_crypto.py`: X25519, Ed25519, HKDF-SHA512, SHA-1/256/512,
  ChaCha20-Poly1305, AES-128-CTR y construcción de nonces.
- `srp6a.py`: SRP-6a de 3072 bits con el PIN estándar de CarPlay `3939`.
- `tlv8.py`: codificador/decodificador TLV8 usado por Pair-Setup/Verify.
- `control_cipher.py`: cifrado por trama del canal RTSP y del canal de eventos.

No importa Qt ni transporte: se puede probar de forma aislada.
