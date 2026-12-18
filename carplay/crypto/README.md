# `carplay/crypto`

Pure protocol cryptography, without application state.

- `airplay_crypto.py`: X25519, Ed25519, HKDF-SHA512, SHA-1/256/512,
  ChaCha20-Poly1305, AES-128-CTR, and nonce construction.
- `srp6a.py`: 3072-bit SRP-6a using the standard CarPlay PIN `3939`.
- `tlv8.py`: TLV8 encoder/decoder used by Pair-Setup/Verify.
- `control_cipher.py`: frame encryption for the RTSP channel and event channel.

It does not depend on Qt or transports and can be tested independently.
